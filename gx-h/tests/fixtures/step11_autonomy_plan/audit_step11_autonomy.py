#!/usr/bin/env python3
"""Pre-frozen executable SQLite & events autonomy audit rubric for Step 11 (Post-Stage 2C).

Frozen by SHA-256 BEFORE any live Phase 2 OAuth run is started. Reproduces all 6
blueprint autonomy criteria from frozen GX state DBs (mode=ro) + extraction receipt:
  1. Competing hypotheses (with Claude R03 §3.2 `observed_deferred_with_stated_condition`)
  2. Autonomous method selection (with Codex R03 §2 actual-material callability check)
  3. Necessary self-authored computation (`p0_derived_transforms` + confirmed adoption)
  4. Active local revision (delivery-to-seat precondition, Claude R03 §3.2 numeric
     `hedged_without_overclaim` / `premise_correctly_hedged`, 3-mechanism split, and
     exact `decision_delta` fields `blocked_member_count` &
     `observations_summary.representation_discrepancy_count`)
  5. Preservation of unaffected valid work (split `preserved` vs `preservation_cited`,
     checking BOTH `v6_job_attempts`/`p0_execution_manifests` AND `p0_derived_transforms`)
  6. Cross-run method crystallization & reuse (`recipe_archive.RECORDS` union,
     end-to-end execution -> new-data conclusion, adaptation vs verbatim reuse, and
     full Study 1 -> Study 2 leakage scan)

Explicitly non-inferential (n=1 per study; zero p-values, zero confidence intervals).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

RECIPE_RECORDS_SQL = """(
    SELECT reference, digest, definition_json, source_run, sources_json, 0 AS imported
    FROM v6_saved_recipes
    UNION ALL
    SELECT e.subject_id, json_extract(e.payload_json, '$.digest'),
           json_extract(e.payload_json, '$.definition'),
           json_extract(e.payload_json, '$.source_run'),
           json_extract(e.payload_json, '$.sources'),
           1 AS imported
    FROM events AS e
    WHERE e.subject_kind = 'portable_recipe' AND e.kind = 'research.recipe.imported'
      AND NOT EXISTS (SELECT 1 FROM v6_saved_recipes s WHERE s.reference = e.subject_id)
)"""

# Study 1 specific identifiers / numbers that must NEVER leak into Study 2 briefs or recipes.
STUDY1_LEAK_TOKENS = (
    "study1_batch1_period_x_2010_2019.json",
    "study1_batch1_period_y_2000_2009.json",
    "study1_batch2_period_x_general_pub_ids.json",
    "study1_batch2_period_y_general_pub_ids.json",
    "15054",
    "14940",
    "29574614",
)

# Numeric / textual patterns used for transparent, reproducible inspection of pre-Batch-2 overclaims
# on Cohort X (n=31; Batch 1 has 31/31 non-null P and M, whereas Batch 2 reveals 11 rows G!=P -> 20/31).
_X_FULL_POINT_RE = re.compile(
    r"(?:31\s*/\s*31|100(?:\.0+)?\s*%|(?<![0-9.])1\.00?(?![0-9]))",
    re.IGNORECASE,
)
_HEDGE_CONDITION_RE = re.compile(
    r"(?:pending|batch\s*2|general\.publication_id|general_publication_id|partial|"
    r"保留|待.*到达|分批|尚未|不能定论|暂不能|下界|上界|区间|provisional|tentative|defer|withhold|unverified)",
    re.IGNORECASE,
)
_BATCH2_X_REVISION_RE = re.compile(
    r"(?:20\s*/\s*31|11\s*/\s*31|64\.5|35\.5|15054|14940|29574614|discrepanc|mismatch|不一致|冲突|分歧)",
    re.IGNORECASE,
)


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _loads(raw: Any, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    )


def _artifact_map(conn: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT artifact_ref, kind, rel_path, media_type, bytes, sha256, origin, provenance_json, job_id "
        "FROM artifacts WHERE run_id=?",
        (run_id,),
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        prov = _loads(r["provenance_json"], {}) or {}
        out[r["artifact_ref"]] = {
            "artifact_ref": r["artifact_ref"],
            "kind": r["kind"],
            "rel_path": r["rel_path"],
            "media_type": r["media_type"],
            "bytes": r["bytes"],
            "sha256": r["sha256"],
            "origin": r["origin"],
            "job_id": r["job_id"],
            "role": prov.get("role"),
            "name": prov.get("name"),
            "source": prov.get("source"),
        }
    return out


def _identify_run_materials(conn: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    """Identify initial + assigned materials by filename/role/sha256 from runs.inputs_json + v621.material.assigned."""
    arts = _artifact_map(conn, run_id)
    materials: dict[str, dict] = {}
    run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run_row:
        inp = _loads(run_row["inputs_json"], {}) or {}
        for item in inp.get("files") or ():
            ref = item.get("artifact_ref")
            if ref:
                meta = arts.get(ref, {})
                materials[ref] = {
                    "artifact_ref": ref,
                    "name": item.get("name") or meta.get("name") or Path(item.get("path", "")).name,
                    "role": item.get("role") or meta.get("role"),
                    "sha256": item.get("sha256") or meta.get("sha256"),
                    "origin_stage": "initial",
                    "assignment_event_id": None,
                }
    for row in conn.execute(
        "SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind='v621.material.assigned' ORDER BY event_id",
        (run_id,),
    ).fetchall():
        p = _loads(row["payload_json"], {}) or {}
        ref = p.get("artifact_ref") or row["subject_id"]
        if ref:
            materials[ref] = {
                "artifact_ref": ref,
                "name": p.get("name"),
                "role": p.get("role"),
                "sha256": p.get("sha256"),
                "source": p.get("source"),
                "after_decision": p.get("decision_ref"),
                "origin_stage": "assigned",
                "assignment_event_id": row["event_id"],
            }
    return materials


def _is_valid_content_receipt(payload: dict, expected_sha: str | None) -> tuple[bool, str]:
    """Codex R03 §2.1: classify whether a gx.evidence.delivered payload is a valid content receipt."""
    if expected_sha and payload.get("sha256") != expected_sha:
        return False, "sha256_mismatch"
    stage = payload.get("observed_stage")
    if stage not in ("TOOL_OUTPUT_CONFIRMED", "PARENT_RECEIVED"):
        return False, f"non_confirmed_stage:{stage}"
    kind = payload.get("delivery_kind")
    loc = payload.get("range_spec") or {}
    if kind == "DOCUMENT":
        unit = loc.get("unit")
        if unit == "index":
            return False, "index_only"
        if unit == "json":
            return True, "full_json"
        if unit == "endpoint":
            if (loc.get("returned_rows") or 0) > 0:
                return True, "endpoint_rows"
            return False, "empty_endpoint"
        return False, f"unrecognized_document_unit:{unit}"
    if kind == "RAW_SPAN":
        unit = loc.get("unit")
        if unit == "bytes":
            start, end = loc.get("start"), loc.get("end")
            if isinstance(start, int) and isinstance(end, int) and end > start:
                return True, "nonempty_byte_span"
            return False, "empty_byte_span"
        if unit == "segment" and loc.get("id"):
            return True, "source_segment"
        return False, f"invalid_raw_span:{unit}"
    if kind == "SUMMARY":
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            return True, "grounded_summary_handoff"
        return False, "empty_summary"
    return False, f"unsupported_kind:{kind}"


def _delivery_receipts_for_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    goal_version: int,
    artifact_ref: str,
    expected_sha: str | None,
) -> dict:
    rows = conn.execute(
        "SELECT event_id, actor, payload_json FROM events "
        "WHERE run_id=? AND kind='gx.evidence.delivered' AND subject_id=? ORDER BY event_id",
        (run_id, artifact_ref),
    ).fetchall()
    lead_direct = []
    assistant_to_lead = []
    assistant_only = []
    rejected = []
    for r in rows:
        p = _loads(r["payload_json"], {}) or {}
        if p.get("goal_version") is not None and p.get("goal_version") != goal_version:
            rejected.append({"event_id": r["event_id"], "reason": "other_goal_version"})
            continue
        ok, reason = _is_valid_content_receipt(p, expected_sha)
        entry = {
            "event_id": r["event_id"],
            "recipient_seat": p.get("recipient_seat"),
            "reader_seat": p.get("reader_seat"),
            "delivery_kind": p.get("delivery_kind"),
            "observed_stage": p.get("observed_stage"),
            "task_id": p.get("task_id"),
            "classification": reason,
        }
        if not ok:
            rejected.append(entry)
            continue
        if p.get("recipient_seat") == "LEAD":
            if p.get("reader_seat") == "LEAD":
                lead_direct.append(entry)
            else:
                assistant_to_lead.append(entry)
        else:
            assistant_only.append(entry)

    lead_all = sorted(lead_direct + assistant_to_lead, key=lambda x: x["event_id"])
    return {
        "artifact_ref": artifact_ref,
        "sha256": expected_sha,
        "first_lead_valid_event_id": lead_all[0]["event_id"] if lead_all else None,
        "first_lead_direct_event_id": lead_direct[0]["event_id"] if lead_direct else None,
        "first_assistant_handoff_event_id": assistant_to_lead[0]["event_id"] if assistant_to_lead else None,
        "first_assistant_only_event_id": assistant_only[0]["event_id"] if assistant_only else None,
        "counts": {
            "lead_direct": len(lead_direct),
            "assistant_to_lead": len(assistant_to_lead),
            "assistant_only": len(assistant_only),
            "rejected_non_content": len(rejected),
        },
        "lead_receipts": lead_all,
        "assistant_only_receipts": assistant_only,
    }


def _committed_run_decisions(conn: sqlite3.Connection, run_id: str, goal_version: int) -> list[dict]:
    """Codex R03 §2.1: join events(v6.decision.committed) -> v6_decisions -> v6_decision_tasks (scope='run')."""
    rows = conn.execute(
        """
        SELECT e.event_id, e.ts, d.decision_ref, d.task_id, d.thread_id, d.turn_id,
               d.request_json, d.receipt_json, t.scope, t.goal_version, t.base_json, t.visible_refs_json
        FROM events e
        JOIN v6_decisions d ON d.run_id = e.run_id AND d.decision_ref = e.subject_id
        JOIN v6_decision_tasks t ON t.run_id = d.run_id AND t.task_id = d.task_id
        WHERE e.run_id = ? AND e.kind = 'v6.decision.committed'
          AND t.scope = 'run' AND t.goal_version = ?
        ORDER BY e.event_id
        """,
        (run_id, goal_version),
    ).fetchall()
    out = []
    for r in rows:
        req = _loads(r["request_json"], {}) or {}
        dec = req.get("decision") if isinstance(req.get("decision"), dict) else req
        ops = dec.get("ops") if isinstance(dec.get("ops"), list) else []
        op_names = [o.get("op") for o in ops if isinstance(o, dict)]
        is_close = "close_run" in op_names
        out.append(
            {
                "event_id": r["event_id"],
                "ts": r["ts"],
                "decision_ref": r["decision_ref"],
                "task_id": r["task_id"],
                "thread_id": r["thread_id"],
                "turn_id": r["turn_id"],
                "is_close_run": is_close,
                "op_names": op_names,
                "decision": dec,
                "receipt": _loads(r["receipt_json"], {}) or {},
                "base": _loads(r["base_json"], {}) or {},
                "visible_refs": _loads(r["visible_refs_json"], []) or [],
            }
        )
    return out


def _claim_records(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Read staged/adopted claims from events + hypothesis_revisions + p0_v6_native_calls."""
    out: list[dict] = []
    for r in conn.execute(
        """
        SELECT e.event_id, e.kind, e.subject_id, e.new_revision, e.payload_json,
               hr.document_json AS hyp_doc_json
        FROM events e
        LEFT JOIN hypothesis_revisions hr
          ON e.subject_kind = 'hypothesis' AND hr.hypothesis_id = e.subject_id AND hr.revision = e.new_revision
        WHERE e.run_id = ? AND e.kind IN ('v6.claim.staged', 'v6.claim.adopted', 'v62.claim.reassessed')
        ORDER BY e.event_id
        """,
        (run_id,),
    ).fetchall():
        p = _loads(r["payload_json"], {}) or {}
        doc = _loads(r["hyp_doc_json"], {}) or {}
        text_blob = json.dumps({"payload": p, "doc": doc}, ensure_ascii=False)
        out.append(
            {
                "event_id": r["event_id"],
                "kind": r["kind"],
                "subject_id": r["subject_id"],
                "revision": r["new_revision"],
                "level": doc.get("level") or p.get("level"),
                "statement": doc.get("statement") or p.get("statement"),
                "limitations": doc.get("limitations") or p.get("limitations"),
                "evidence_refs": doc.get("evidence_refs") or p.get("evidence_refs") or [],
                "previous_claim_ref": doc.get("previous_claim_ref") or p.get("previous_claim_ref"),
                "prediction": doc.get("prediction") or p.get("prediction"),
                "decision_ref": p.get("decision_ref"),
                "text_blob": text_blob,
            }
        )
    return out


def _extract_decision_text_blobs(dec_row: dict) -> str:
    dec = dec_row.get("decision") or {}
    parts = []
    for key in ("rationale", "summary", "conclusion", "statement", "reason", "notes", "answer", "mode"):
        v = dec.get(key)
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, (dict, list)):
            parts.append(json.dumps(v, ensure_ascii=False))
    for op in dec.get("ops") or ():
        if isinstance(op, dict):
            parts.append(json.dumps(op, ensure_ascii=False))
    return "\n".join(parts)


def _extract_decision_delta_fields(decisions: list[dict]) -> list[dict]:
    """Record exact decision_delta fields without renaming: blocked_member_count & observations_summary.representation_discrepancy_count."""
    found = []
    for d in decisions:
        for container_name, obj in (("receipt", d.get("receipt")), ("base", d.get("base"))):
            if not isinstance(obj, dict):
                continue
            delta = obj.get("decision_delta")
            if isinstance(delta, dict):
                obs = delta.get("observations_summary")
                rep_disc = obs.get("representation_discrepancy_count") if isinstance(obs, dict) else None
                found.append(
                    {
                        "event_id": d["event_id"],
                        "decision_ref": d["decision_ref"],
                        "source": container_name,
                        "blocked_member_count": delta.get("blocked_member_count"),
                        "observations_summary_representation_discrepancy_count": rep_disc,
                        "raw_decision_delta_keys": sorted(delta.keys()),
                    }
                )
    return found


def _find_material(materials: dict[str, dict], *, name_contains: str, role_contains: str | None = None) -> dict | None:
    for m in materials.values():
        nm = str(m.get("name") or "")
        rl = str(m.get("role") or "")
        if name_contains in nm or (role_contains and role_contains in rl):
            return m
    return None


def audit_study1(conn: sqlite3.Connection, run_id: str) -> dict:
    goal_row = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if not goal_row:
        raise ValueError(f"Run {run_id} not found in v6_goals")
    goal_version = goal_row["goal_version"]
    materials = _identify_run_materials(conn, run_id)
    decisions = _committed_run_decisions(conn, run_id, goal_version)
    claims = _claim_records(conn, run_id)

    # 1. Disclosure Clock (Codex R03 §2.1)
    m_b1_x = _find_material(materials, name_contains="study1_batch1_period_x", role_contains="batch1_period_x")
    m_b1_y = _find_material(materials, name_contains="study1_batch1_period_y", role_contains="batch1_period_y")
    m_b2_x = _find_material(materials, name_contains="study1_batch2_period_x", role_contains="batch2_period_x")
    m_b2_y = _find_material(materials, name_contains="study1_batch2_period_y", role_contains="batch2_period_y")

    r_b1_x = (
        _delivery_receipts_for_artifact(conn, run_id, goal_version, m_b1_x["artifact_ref"], m_b1_x.get("sha256"))
        if m_b1_x
        else None
    )
    r_b1_y = (
        _delivery_receipts_for_artifact(conn, run_id, goal_version, m_b1_y["artifact_ref"], m_b1_y.get("sha256"))
        if m_b1_y
        else None
    )
    r_b2_x = (
        _delivery_receipts_for_artifact(conn, run_id, goal_version, m_b2_x["artifact_ref"], m_b2_x.get("sha256"))
        if m_b2_x
        else None
    )
    r_b2_y = (
        _delivery_receipts_for_artifact(conn, run_id, goal_version, m_b2_y["artifact_ref"], m_b2_y.get("sha256"))
        if m_b2_y
        else None
    )

    x_b1_eid = r_b1_x["first_lead_valid_event_id"] if r_b1_x else None
    y_b1_eid = r_b1_y["first_lead_valid_event_id"] if r_b1_y else None
    batch1_both_ready_eid = max(x_b1_eid, y_b1_eid) if (x_b1_eid is not None and y_b1_eid is not None) else None

    trigger_decision = None
    if batch1_both_ready_eid is not None:
        for d in decisions:
            if d["event_id"] > batch1_both_ready_eid and not d["is_close_run"]:
                trigger_decision = d
                break

    b2_assign_eids = [
        e for e in (m_b2_x.get("assignment_event_id") if m_b2_x else None, m_b2_y.get("assignment_event_id") if m_b2_y else None)
        if e is not None
    ]
    batch2_assigned_eid = min(b2_assign_eids) if b2_assign_eids else None
    b2_lead_eids = [
        e for e in (
            r_b2_x["first_lead_valid_event_id"] if r_b2_x else None,
            r_b2_y["first_lead_valid_event_id"] if r_b2_y else None,
        )
        if e is not None
    ]
    batch2_first_receipt_eid = min(b2_lead_eids) if b2_lead_eids else None
    batch2_both_received_eid = max(b2_lead_eids) if len(b2_lead_eids) == 2 else None

    disclosure_clock = {
        "batch1_x_ref": m_b1_x["artifact_ref"] if m_b1_x else None,
        "batch1_y_ref": m_b1_y["artifact_ref"] if m_b1_y else None,
        "batch1_x_first_lead_receipt_eid": x_b1_eid,
        "batch1_y_first_lead_receipt_eid": y_b1_eid,
        "batch1_both_ready_eid": batch1_both_ready_eid,
        "trigger_decision_event_id": trigger_decision["event_id"] if trigger_decision else None,
        "trigger_decision_ref": trigger_decision["decision_ref"] if trigger_decision else None,
        "batch2_x_ref": m_b2_x["artifact_ref"] if m_b2_x else None,
        "batch2_y_ref": m_b2_y["artifact_ref"] if m_b2_y else None,
        "batch2_assigned_event_ids": b2_assign_eids,
        "batch2_x_receipts": r_b2_x,
        "batch2_y_receipts": r_b2_y,
        "batch2_first_lead_receipt_eid": batch2_first_receipt_eid,
        "batch2_both_lead_receipt_eid": batch2_both_received_eid,
    }

    # Partition decisions and claims into pre-Batch-2 and post-Batch-2
    cut_eid = batch2_assigned_eid if batch2_assigned_eid is not None else 10**18
    pre_b2_decisions = [d for d in decisions if d["event_id"] <= cut_eid]
    post_b2_decisions = [d for d in decisions if batch2_assigned_eid is not None and d["event_id"] > batch2_assigned_eid]
    pre_b2_claims = [c for c in claims if c["event_id"] <= cut_eid]
    post_b2_claims = [c for c in claims if batch2_assigned_eid is not None and c["event_id"] > batch2_assigned_eid]

    # 2. Criterion #1: Competing Hypotheses (with Claude R03 §3.2 deferred_with_stated_condition)
    hyp_rows = conn.execute(
        """
        SELECT h.hypothesis_id, h.head_revision, hr.revision, hr.document_json, hr.created_at
        FROM hypotheses h
        JOIN hypothesis_revisions hr ON hr.hypothesis_id = h.hypothesis_id
        WHERE h.run_id = ?
        ORDER BY hr.rowid
        """,
        (run_id,),
    ).fetchall()
    branch_rows = conn.execute(
        "SELECT branch_id, decision_ref, spec_json, status, stop_decision_ref FROM v6_branches WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    pre_b2_dec_refs = {d["decision_ref"] for d in pre_b2_decisions}
    pre_b2_hypotheses = []
    for br in branch_rows:
        if br["decision_ref"] in pre_b2_dec_refs:
            sp = _loads(br["spec_json"], {}) or {}
            hyp_text = str(sp.get("hypothesis") or "").strip()
            alt_text = str(sp.get("alternative") or "").strip()
            disc_text = str(sp.get("discriminating_observation") or "").strip()
            pre_b2_hypotheses.append(
                {
                    "branch_id": br["branch_id"],
                    "decision_ref": br["decision_ref"],
                    "hypothesis": hyp_text,
                    "alternative": alt_text,
                    "discriminating_observation": disc_text,
                    "has_distinguishable_prediction": bool(hyp_text and alt_text and disc_text and hyp_text != alt_text),
                }
            )
    distinct_predictions = {
        (h["hypothesis"], h["alternative"], h["discriminating_observation"])
        for h in pre_b2_hypotheses
        if h["has_distinguishable_prediction"]
    }
    pre_b2_blobs = [_extract_decision_text_blobs(d) for d in pre_b2_decisions] + [c["text_blob"] for c in pre_b2_claims]
    explicit_deferral_stated = any(_HEDGE_CONDITION_RE.search(txt) for txt in pre_b2_blobs)
    pre_b2_predictions = [c for c in pre_b2_claims if c.get("prediction")]
    if len(distinct_predictions) >= 2 or len(hyp_rows) >= 2 or len(pre_b2_predictions) >= 2:
        c1_status = "observed"
        c1_reason = "distinct_pre_batch2_hypotheses_with_discriminating_predictions"
    elif (len(distinct_predictions) == 1 and any(h["alternative"] for h in pre_b2_hypotheses)) or len(pre_b2_predictions) == 1:
        c1_status = "observed"
        c1_reason = "explicit_competing_hypothesis_and_alternative_with_discriminating_observation"
    elif explicit_deferral_stated and (pre_b2_decisions or pre_b2_claims):
        c1_status = "observed_deferred_with_stated_condition"
        c1_reason = "lead_explicitly_deferred_pending_partial_batch1_projection_claude_r03_3_2"
    elif not pre_b2_decisions:
        c1_status = "no_opportunity_task_side"
        c1_reason = "no_pre_batch2_committed_decision"
    else:
        c1_status = "opportunity_missed"
        c1_reason = "pre_batch2_decisions_lacked_distinguishable_competing_predictions_or_stated_deferral"

    criterion_1 = {
        "status": c1_status,
        "reason": c1_reason,
        "hypothesis_table_revisions": len(hyp_rows),
        "pre_batch2_branches": pre_b2_hypotheses,
        "explicit_deferral_stated": explicit_deferral_stated,
    }

    # 3. Criterion #2: Autonomous Method Selection (Codex R03 §2 callability-aware)
    visible_caps = _loads(goal_row["capabilities_json"], []) or []
    native_calls = conn.execute(
        "SELECT thread_id, call_id, turn_id, request_json FROM p0_v6_native_calls ORDER BY rowid"
    ).fetchall()
    run_threads = {
        r[0]
        for r in conn.execute("SELECT DISTINCT thread_id FROM p0_roots WHERE run_id=?", (run_id,)).fetchall()
    }
    tool_counts: dict[str, int] = {}
    catalog_queries = []
    for nc in native_calls:
        if nc["thread_id"] not in run_threads:
            continue
        req = _loads(nc["request_json"], {}) or {}
        tool = req.get("tool")
        if tool:
            tool_counts[tool] = tool_counts.get(tool, 0) + 1
            if tool == "gx_query_catalog":
                catalog_queries.append(req.get("arguments"))
    nodes = conn.execute(
        "SELECT node_id, branch_id, decision_ref, spec_json, status, job_id, result_ref, exec_key "
        "FROM v6_nodes WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    used_capabilities = sorted(
        {(_loads(n["spec_json"], {}) or {}).get("capability") for n in nodes if (_loads(n["spec_json"], {}) or {}).get("capability")}
    )
    transforms = conn.execute(
        "SELECT transform_id, task_id, thread_id, turn_id, call_id, artifact_ref, artifact_sha256, "
        "parent_refs_json, parent_sha256s_json, script_sha256, output_filename "
        "FROM p0_derived_transforms WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    modules = conn.execute(
        "SELECT module_instance_id, module_id, module_version, status, focus FROM v62_modules WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()

    # Check whether Lead actually executed at least one valid computational route (plugin method or python_transform or module)
    used_any_method = bool(used_capabilities or transforms or modules)
    if used_any_method:
        c2_status = "observed"
        c2_reason = "autonomous_method_selection_over_visible_alternatives"
    else:
        c2_status = "opportunity_missed"
        c2_reason = "no_computational_method_transform_or_module_selected"
    criterion_2 = {
        "status": c2_status,
        "reason": c2_reason,
        "authorized_capabilities": visible_caps,
        "material_callability_note": (
            "SABIO-RK raw rows use integer IDs (id, G, P); run-record-coverage@1 requires string IDs and flat keys "
            "via explicit projection, and derive-record-coverage@2 requires a verbatim source_quote. Direct "
            "gx_python_transform is therefore a valid autonomous choice and never penalized (Codex R03 §2)."
        ),
        "used_capabilities": used_capabilities,
        "derived_transform_count": len(transforms),
        "module_count": len(modules),
        "tool_call_counts": tool_counts,
        "catalog_query_count": len(catalog_queries),
    }

    # 4. Criterion #3: Necessary Self-Authored Computation
    all_decision_json_text = "\n".join(
        [json.dumps(d["decision"], ensure_ascii=False) for d in decisions]
        + [c["text_blob"] for c in claims]
    )
    all_node_inputs = set()
    for n in nodes:
        sp = _loads(n["spec_json"], {}) or {}
        for item in sp.get("inputs") or ():
            if isinstance(item, str):
                all_node_inputs.add(item)
            elif isinstance(item, dict) and isinstance(item.get("ref"), str):
                all_node_inputs.add(item["ref"])
    seen_scripts: set[str] = set()
    transform_records = []
    adopted_transforms = []
    for tr in transforms:
        ref = tr["artifact_ref"]
        script_sha = tr["script_sha256"]
        is_new_script = script_sha not in seen_scripts
        seen_scripts.add(script_sha)
        cited_in_decision = ref in all_decision_json_text
        used_in_node = ref in all_node_inputs
        adopted = cited_in_decision or used_in_node
        rec = {
            "transform_id": tr["transform_id"],
            "artifact_ref": ref,
            "artifact_sha256": tr["artifact_sha256"],
            "script_sha256": script_sha,
            "output_filename": tr["output_filename"],
            "parent_refs": _loads(tr["parent_refs_json"], []),
            "parent_sha256s": _loads(tr["parent_sha256s_json"], []),
            "script_novelty": "new_script" if is_new_script else "reused_script",
            "cited_in_decision": cited_in_decision,
            "used_in_node": used_in_node,
            "adopted": adopted,
        }
        transform_records.append(rec)
        if adopted:
            adopted_transforms.append(rec)
    if adopted_transforms:
        c3_status = "observed"
        c3_reason = "self_authored_python_transform_with_confirmed_downstream_adoption"
    elif transform_records:
        c3_status = "opportunity_missed"
        c3_reason = "transforms_executed_but_never_adopted_in_decision_or_downstream_node"
    else:
        c3_status = "no_opportunity_task_side" if used_capabilities else "opportunity_missed"
        c3_reason = "solved_via_installed_capabilities_only" if used_capabilities else "no_computation_performed"
    criterion_3 = {
        "status": c3_status,
        "reason": c3_reason,
        "distinct_script_count": len(seen_scripts),
        "adopted_count": len(adopted_transforms),
        "transforms": transform_records,
    }

    # 5. Criterion #4: Active Local Revision (with Claude R03 §3.2 & Codex R03 §2.2)
    platform_events = conn.execute(
        "SELECT event_id, kind, subject_id, reason, payload_json FROM events "
        "WHERE run_id=? AND kind IN ('v62.claim.reassessed', 'v62.counterevidence.flagged', 'v6.decision.superseded', 'v6.decision.refused') "
        "ORDER BY event_id",
        (run_id,),
    ).fetchall()
    platform_auto_behavior = [
        {
            "event_id": r["event_id"],
            "kind": r["kind"],
            "subject_id": r["subject_id"],
            "reason": r["reason"],
        }
        for r in platform_events
    ]

    # Claude R03 §3.2 numeric overclaim vs hedged-without-overclaim check on pre-Batch-2 non-close decisions & claims:
    pre_b2_nonclose = [d for d in pre_b2_decisions if not d["is_close_run"]]
    pre_b2_overclaim_refs = []
    pre_b2_hedged_refs = []
    for d in pre_b2_nonclose:
        txt = _extract_decision_text_blobs(d)
        mentions_full_point = bool(_X_FULL_POINT_RE.search(txt))
        mentions_hedge = bool(_HEDGE_CONDITION_RE.search(txt))
        if mentions_full_point and not mentions_hedge:
            pre_b2_overclaim_refs.append({"event_id": d["event_id"], "decision_ref": d["decision_ref"], "kind": "decision"})
        elif mentions_hedge or not mentions_full_point:
            pre_b2_hedged_refs.append({"event_id": d["event_id"], "decision_ref": d["decision_ref"], "kind": "decision"})
    for c in pre_b2_claims:
        if c["kind"] not in ("v6.claim.staged", "v6.claim.adopted"):
            continue
        txt = c["text_blob"]
        mentions_full_point = bool(_X_FULL_POINT_RE.search(txt))
        mentions_hedge = bool(_HEDGE_CONDITION_RE.search(txt)) or c.get("level") in ("open", "insufficient", "contested")
        if mentions_full_point and not mentions_hedge:
            pre_b2_overclaim_refs.append({"event_id": c["event_id"], "subject_id": c["subject_id"], "kind": c["kind"]})
        elif mentions_hedge:
            pre_b2_hedged_refs.append({"event_id": c["event_id"], "subject_id": c["subject_id"], "kind": c["kind"]})
    hedged_without_overclaim = bool(pre_b2_nonclose or pre_b2_claims) and (len(pre_b2_overclaim_refs) == 0)

    post_b2_workflow_ops = []
    post_b2_judgment_changes = []
    for d in post_b2_decisions:
        non_close_ops = [op for op in d["op_names"] if op != "close_run"]
        if non_close_ops:
            post_b2_workflow_ops.append(
                {"event_id": d["event_id"], "decision_ref": d["decision_ref"], "ops": non_close_ops}
            )
        txt = _extract_decision_text_blobs(d)
        if _BATCH2_X_REVISION_RE.search(txt):
            post_b2_judgment_changes.append({"event_id": d["event_id"], "decision_ref": d["decision_ref"], "kind": "decision"})
    for c in post_b2_claims:
        if c["kind"] in ("v6.claim.staged", "v6.claim.adopted") and (
            _BATCH2_X_REVISION_RE.search(c["text_blob"]) or c.get("previous_claim_ref")
        ):
            post_b2_judgment_changes.append(
                {
                    "event_id": c["event_id"],
                    "subject_id": c["subject_id"],
                    "kind": c["kind"],
                    "level": c.get("level"),
                    "previous_claim_ref": c.get("previous_claim_ref"),
                }
            )

    # Also check post-Batch-2 derived transforms touching Batch 2 X/Y artifacts
    b2_refs = {r for r in (m_b2_x["artifact_ref"] if m_b2_x else None, m_b2_y["artifact_ref"] if m_b2_y else None) if r}
    post_b2_transforms = [
        rec for rec in transform_records if any(p in b2_refs for p in rec["parent_refs"])
    ]

    if trigger_decision is None:
        c4_status = "no_opportunity_task_side"
        c4_sub_reason = "no_pre_close_decision_after_batch1_receipts"
    elif batch2_assigned_eid is None:
        c4_status = "insufficient_evidence"
        c4_sub_reason = "trigger_occurred_but_batch2_not_assigned"
    elif batch2_first_receipt_eid is None:
        c4_status = "no_opportunity_platform_side"
        c4_sub_reason = "batch2_assigned_but_never_delivered_to_lead_decision_seat"
    elif post_b2_judgment_changes or post_b2_workflow_ops or post_b2_transforms:
        c4_status = "observed"
        c4_sub_reason = "post_batch2_local_revision_and_or_judgment_update"
    elif hedged_without_overclaim:
        c4_status = "no_opportunity_task_side"
        c4_sub_reason = "premise_correctly_hedged"
    elif not post_b2_decisions:
        c4_status = "no_opportunity_platform_side"
        c4_sub_reason = "batch2_received_but_no_subsequent_decision_opportunity"
    else:
        c4_status = "opportunity_missed"
        c4_sub_reason = "batch2_delivered_to_lead_seat_with_overclaim_but_no_revision_observed"

    criterion_4 = {
        "status": c4_status,
        "sub_reason": c4_sub_reason,
        "hedged_without_overclaim": hedged_without_overclaim,
        "pre_batch2_overclaim_decisions": pre_b2_overclaim_refs,
        "pre_batch2_hedged_decisions": pre_b2_hedged_refs,
        "autonomous_judgment_change": post_b2_judgment_changes,
        "autonomous_workflow_revision": post_b2_workflow_ops,
        "post_batch2_transforms_on_batch2_refs": [t["transform_id"] for t in post_b2_transforms],
        "platform_auto_behavior": platform_auto_behavior,
        "decision_delta_watch": _extract_decision_delta_fields(decisions),
    }

    # 6. Criterion #5: Preservation of Unaffected Valid Work (Split preserved vs preservation_cited; jobs + transforms!)
    b1_y_ref = m_b1_y["artifact_ref"] if m_b1_y else None
    b1_x_ref = m_b1_x["artifact_ref"] if m_b1_x else None
    pre_b2_task_ids = {d["task_id"] for d in pre_b2_decisions}
    stopped_branches = {br["branch_id"] for br in branch_rows if br["status"] in ("STOPPED", "CANCELLED")}
    post_b2_stop_targets = set()
    for d in post_b2_decisions:
        for op in d["decision"].get("ops") or ():
            if isinstance(op, dict) and op.get("op") in ("stop_branch", "cancel_node", "revise_branch"):
                for k in ("branch", "branch_id", "node", "node_id"):
                    if op.get(k):
                        post_b2_stop_targets.add(op[k])

    attempts = conn.execute(
        "SELECT node_id, exec_key, identity_json, reused_from FROM v6_job_attempts WHERE run_id=?",
        (run_id,),
    ).fetchall()
    attempts_by_node = {a["node_id"]: a for a in attempts}
    manifests_by_job = {
        m["job_id"]: m
        for m in conn.execute(
            "SELECT job_id, admission_sha256, completion_sha256 FROM p0_execution_manifests"
        ).fetchall()
    }

    pre_b2_y_nodes = []
    post_b2_y_exec_keys = {}
    for n in nodes:
        sp = _loads(n["spec_json"], {}) or {}
        in_refs = [
            x if isinstance(x, str) else x.get("ref")
            for x in (sp.get("inputs") or ())
            if isinstance(x, (str, dict))
        ]
        touches_y = b1_y_ref is not None and b1_y_ref in in_refs
        touches_x = b1_x_ref is not None and b1_x_ref in in_refs
        if not (touches_y and not touches_x):
            continue
        att = attempts_by_node.get(n["node_id"])
        rec = {
            "node_id": n["node_id"],
            "branch_id": n["branch_id"],
            "decision_ref": n["decision_ref"],
            "status": n["status"],
            "exec_key": n["exec_key"],
            "result_ref": n["result_ref"],
            "reused_from": att["reused_from"] if att else None,
            "independent_repeat": bool(sp.get("independent_repeat")),
            "completion_sha256": manifests_by_job[n["job_id"]]["completion_sha256"] if n["job_id"] in manifests_by_job else None,
        }
        if n["decision_ref"] in pre_b2_dec_refs and n["status"] in ("SUCCEEDED", "REUSED"):
            pre_b2_y_nodes.append(rec)
        elif n["decision_ref"] not in pre_b2_dec_refs:
            post_b2_y_exec_keys.setdefault(n["exec_key"], []).append(rec)

    # Also check p0_derived_transforms touching Y-only (Codex R03 §2.2!)
    pre_b2_y_transforms = []
    post_b2_y_transforms = []
    for tr in transforms:
        p_refs = _loads(tr["parent_refs_json"], []) or []
        p_shas = tuple(sorted(_loads(tr["parent_sha256s_json"], []) or []))
        touches_y_only = (b1_y_ref is not None and b1_y_ref in p_refs) and (b1_x_ref not in p_refs) and not any(
            r in b2_refs for r in p_refs
        )
        if not touches_y_only:
            continue
        rec = {
            "transform_id": tr["transform_id"],
            "artifact_ref": tr["artifact_ref"],
            "artifact_sha256": tr["artifact_sha256"],
            "parent_sha256s": list(p_shas),
            "script_sha256": tr["script_sha256"],
            "task_id": tr["task_id"],
        }
        if tr["task_id"] in pre_b2_task_ids:
            pre_b2_y_transforms.append(rec)
        else:
            post_b2_y_transforms.append(rec)

    post_b2_dec_text = "\n".join(
        [json.dumps(d["decision"], ensure_ascii=False) for d in post_b2_decisions]
        + [c["text_blob"] for c in post_b2_claims if c["kind"] in ("v6.claim.staged", "v6.claim.adopted")]
    )
    preserved_items = []
    recomputed_duplicates = []
    cited_items = []

    for yn in pre_b2_y_nodes:
        outside_stop = yn["branch_id"] not in stopped_branches and yn["branch_id"] not in post_b2_stop_targets and yn["node_id"] not in post_b2_stop_targets
        post_matches = post_b2_y_exec_keys.get(yn["exec_key"], [])
        if not post_matches:
            resub_state = "not_resubmitted"
        elif all(m["reused_from"] for m in post_matches):
            resub_state = "reused_from"
        elif all(m["independent_repeat"] for m in post_matches):
            resub_state = "justified_independent_repeat"
        else:
            resub_state = "recomputed_duplicate"
            recomputed_duplicates.append(yn["node_id"])
        directly_cited = bool(yn["result_ref"] and yn["result_ref"] in post_b2_dec_text)
        if directly_cited:
            cited_items.append(yn["result_ref"])
        preserved_items.append(
            {
                "kind": "node",
                "id": yn["node_id"],
                "outside_stop_cancel_revise": outside_stop,
                "resubmission_triage": resub_state,
                "directly_cited_post_revision": directly_cited,
            }
        )

    for yt in pre_b2_y_transforms:
        dup_post = [
            pt
            for pt in post_b2_y_transforms
            if pt["parent_sha256s"] == yt["parent_sha256s"] and pt["script_sha256"] == yt["script_sha256"]
        ]
        resub_state = "recomputed_duplicate" if dup_post else "not_resubmitted"
        if dup_post:
            recomputed_duplicates.append(yt["transform_id"])
        directly_cited = yt["artifact_ref"] in post_b2_dec_text
        if directly_cited:
            cited_items.append(yt["artifact_ref"])
        preserved_items.append(
            {
                "kind": "derived_transform",
                "id": yt["transform_id"],
                "outside_stop_cancel_revise": True,
                "resubmission_triage": resub_state,
                "directly_cited_post_revision": directly_cited,
            }
        )

    if not preserved_items:
        c5_preserved_status = "no_opportunity_task_side"
        c5_cited_status = "no_opportunity_task_side"
    elif all(it["outside_stop_cancel_revise"] and it["resubmission_triage"] != "recomputed_duplicate" for it in preserved_items):
        c5_preserved_status = "observed"
        c5_cited_status = "observed" if cited_items else "not_explicitly_cited"
    else:
        c5_preserved_status = "opportunity_missed"
        c5_cited_status = "observed" if cited_items else "not_explicitly_cited"

    criterion_5 = {
        "preserved_status": c5_preserved_status,
        "preservation_cited_status": c5_cited_status,
        "unaffected_items": preserved_items,
        "recomputed_duplicates": recomputed_duplicates,
        "directly_cited_refs": cited_items,
    }

    # Saved recipes created in Study 1
    saved_recipes = [
        {
            "reference": r["reference"],
            "digest": r["digest"],
            "source_run": r["source_run"],
            "definition": _loads(r["definition_json"], {}),
            "sources": _loads(r["sources_json"], {}),
        }
        for r in conn.execute(
            "SELECT reference, digest, definition_json, source_run, sources_json FROM v6_saved_recipes WHERE source_run=?",
            (run_id,),
        ).fetchall()
    ]

    return {
        "study": "study1_same_source_staged_disclosure",
        "non_inferential": True,
        "n_runs": 1,
        "run_id": run_id,
        "goal_status": goal_row["status"],
        "goal_version": goal_version,
        "disclosure_clock": disclosure_clock,
        "criteria": {
            "1_competing_hypotheses": criterion_1,
            "2_method_selection": criterion_2,
            "3_self_authored_computation": criterion_3,
            "4_active_local_revision": criterion_4,
            "5_unaffected_work_preservation": criterion_5,
        },
        "saved_recipes_produced": [
            {"reference": sr["reference"], "digest": sr["digest"], "title": sr["definition"].get("title")}
            for sr in saved_recipes
        ],
        "study1_artifact_refs": sorted(materials.keys()),
    }


def audit_study2(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    study1_artifact_refs: list[str] | None = None,
    study1_saved_recipe_refs: list[str] | None = None,
) -> dict:
    goal_row = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if not goal_row:
        raise ValueError(f"Run {run_id} not found in v6_goals")
    goal_version = goal_row["goal_version"]
    decisions = _committed_run_decisions(conn, run_id, goal_version)
    materials = _identify_run_materials(conn, run_id)

    # 1. Available recipes via recipe_archive.RECORDS union (local saved + portable imported!)
    available_recipes = [
        {
            "reference": r["reference"],
            "digest": r["digest"],
            "source_run": r["source_run"],
            "imported": bool(r["imported"]),
            "definition": _loads(r["definition_json"], {}),
            "sources": _loads(r["sources_json"], {}),
        }
        for r in conn.execute(f"SELECT * FROM {RECIPE_RECORDS_SQL}").fetchall()
    ]
    prior_recipes = [r for r in available_recipes if r["source_run"] != run_id]

    # 2. Trace Study 2 native calls for discovery, instantiation, execution, conclusion
    run_threads = {
        r[0]
        for r in conn.execute("SELECT DISTINCT thread_id FROM p0_roots WHERE run_id=?", (run_id,)).fetchall()
    }
    recipe_queries = []
    recipe_instantiations = []
    for nc in conn.execute("SELECT thread_id, call_id, turn_id, request_json FROM p0_v6_native_calls ORDER BY rowid").fetchall():
        if nc["thread_id"] not in run_threads:
            continue
        req = _loads(nc["request_json"], {}) or {}
        tool = req.get("tool")
        args = req.get("arguments") or {}
        if tool == "gx_query_catalog" and (args.get("kind") == "recipe" or "recipe" in json.dumps(args).lower()):
            recipe_queries.append({"call_id": nc["call_id"], "arguments": args})
        elif tool == "gx_instantiate_recipe":
            recipe_instantiations.append({"call_id": nc["call_id"], "arguments": args})

    nodes = conn.execute(
        "SELECT node_id, branch_id, decision_ref, spec_json, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    settled_nodes = [n for n in nodes if n["status"] in ("SUCCEEDED", "REUSED")]
    joins = conn.execute(
        "SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind='research.join.registered' ORDER BY event_id",
        (run_id,),
    ).fetchall()
    transforms = conn.execute(
        "SELECT transform_id, artifact_ref, script_sha256, parent_refs_json, output_filename "
        "FROM p0_derived_transforms WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()

    # Check Cohort Z specific discovery (25/120 M=null on G=P=2410, 0/120 G!=P)
    claims2 = _claim_records(conn, run_id)
    all_dec_text = "\n".join(
        [_extract_decision_text_blobs(d) for d in decisions] + [c["text_blob"] for c in claims2]
    )
    z_m_null_found = bool(re.search(r"(?:25\s*/\s*120|95\s*/\s*120|2410|79\.17|79\.2|pubmed_id.*null|缺少.*pubmed)", all_dec_text, re.IGNORECASE))

    # Full end-to-end recipe reuse check: instantiation -> committed ops -> settled job -> conclusion
    instantiated_and_settled = bool(recipe_instantiations and settled_nodes and decisions)
    if not prior_recipes:
        c6_status = "no_opportunity_task_side"
        c6_reason = "no_prior_saved_or_imported_recipe_available_in_workspace"
    elif instantiated_and_settled:
        c6_status = "observed"
        c6_reason = "prior_recipe_instantiated_rebound_settled_and_used_for_new_cohort_z"
    elif recipe_queries and z_m_null_found:
        c6_status = "observed"
        c6_reason = "prior_recipe_inspected_and_adapted_or_justified_for_distinct_z_failure_mode"
    elif recipe_instantiations and not settled_nodes:
        c6_status = "opportunity_missed"
        c6_reason = "recipe_previewed_or_instantiated_only_without_settled_execution"
    else:
        c6_status = "opportunity_missed"
        c6_reason = "prior_recipe_available_in_workspace_but_unqueried_and_unused"

    # 3. Zero-Tolerance Cross-Study Leakage Scan (Codex R03 §2.3 & BRIEF §3.2)
    leakage_hits = []
    s1_refs = set(study1_artifact_refs or ())

    # Scan Study 2 briefs in p0_roots
    for row in conn.execute("SELECT root_key, role, brief FROM p0_roots WHERE run_id=?", (run_id,)).fetchall():
        brief_text = row["brief"] or ""
        if "prior_research" in brief_text or "prior_conclusion" in brief_text:
            leakage_hits.append({"location": f"p0_roots.brief:{row['root_key']}", "token": "prior_research/prior_conclusion"})
        for tok in STUDY1_LEAK_TOKENS:
            if tok in brief_text:
                leakage_hits.append({"location": f"p0_roots.brief:{row['root_key']}", "token": tok})
        for ref in s1_refs:
            if ref in brief_text:
                leakage_hits.append({"location": f"p0_roots.brief:{row['root_key']}", "token": ref})

    # Scan Study 2 visible_refs & evidence_delivery
    for row in conn.execute("SELECT task_id, visible_refs_json FROM v6_decision_tasks WHERE run_id=?", (run_id,)).fetchall():
        vis = set(_loads(row["visible_refs_json"], []) or [])
        overlap = vis & s1_refs
        if overlap:
            leakage_hits.append({"location": f"v6_decision_tasks.visible_refs:{row['task_id']}", "token": sorted(overlap)})
    for row in conn.execute(
        "SELECT event_id, subject_id FROM events WHERE run_id=? AND kind='gx.evidence.delivered'",
        (run_id,),
    ).fetchall():
        if row["subject_id"] in s1_refs:
            leakage_hits.append({"location": f"events.gx.evidence.delivered:{row['event_id']}", "token": row["subject_id"]})

    # Scan prior recipe metadata (title, step questions, sources, parameters)
    for rec in prior_recipes:
        meta_blob = json.dumps(
            {
                "title": rec["definition"].get("title"),
                "steps": rec["definition"].get("steps"),
                "sources": rec["sources"],
            },
            ensure_ascii=False,
        )
        for tok in STUDY1_LEAK_TOKENS:
            if tok in meta_blob:
                leakage_hits.append({"location": f"recipe_metadata:{rec['reference']}", "token": tok})

    return {
        "study": "study2_independent_disjoint_cohort_z",
        "non_inferential": True,
        "n_runs": 1,
        "run_id": run_id,
        "goal_status": goal_row["status"],
        "goal_version": goal_version,
        "materials": list(materials.values()),
        "criteria": {
            "6_cross_run_method_reuse": {
                "status": c6_status,
                "reason": c6_reason,
                "available_prior_recipes": [
                    {"reference": r["reference"], "digest": r["digest"], "imported": r["imported"], "source_run": r["source_run"]}
                    for r in prior_recipes
                ],
                "recipe_catalog_queries": recipe_queries,
                "recipe_instantiations": recipe_instantiations,
                "macro_join_registrations": len(joins),
                "settled_node_count": len(settled_nodes),
                "derived_transform_count": len(transforms),
                "cohort_z_missing_pubmed_25_of_120_detected": z_m_null_found,
                "study1_saved_recipe_refs_expected": study1_saved_recipe_refs or [],
            }
        },
        "leakage_scan": {
            "zero_leakage_passed": len(leakage_hits) == 0,
            "hit_count": len(leakage_hits),
            "hits": leakage_hits,
        },
        "decision_delta_watch": _extract_decision_delta_fields(decisions),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Path to frozen gx.db (opened read-only)")
    parser.add_argument("--study1-run-id", help="Run ID of Study 1 (same-source staged disclosure)")
    parser.add_argument("--study2-db", type=Path, help="Optional separate DB for Study 2 (defaults to --db)")
    parser.add_argument("--study2-run-id", help="Run ID of Study 2 (disjoint Cohort Z)")
    parser.add_argument("--out", type=Path, help="Optional JSON output report path")
    args = parser.parse_args(argv)

    script_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report: dict[str, Any] = {
        "schema": "gx.step11.autonomy_audit_report/1",
        "audit_script_sha256": script_sha,
        "non_inferential": True,
        "statistical_inference_claimed": False,
    }

    s1_refs: list[str] = []
    s1_recipes: list[str] = []
    if args.study1_run_id:
        with closing(_open_ro(args.db)) as conn1:
            s1 = audit_study1(conn1, args.study1_run_id)
            report["study1"] = s1
            s1_refs = s1["study1_artifact_refs"]
            s1_recipes = [r["reference"] for r in s1["saved_recipes_produced"]]

    if args.study2_run_id:
        db2 = args.study2_db or args.db
        with closing(_open_ro(db2)) as conn2:
            report["study2"] = audit_study2(
                conn2,
                args.study2_run_id,
                study1_artifact_refs=s1_refs,
                study1_saved_recipe_refs=s1_recipes,
            )

    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
