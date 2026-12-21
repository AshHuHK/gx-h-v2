"""Step 20 (Phase 8 Track 8D): Reusable offline verification and telemetry audit library.

Strictly read-only against SQLite DBs (`mode=ro&immutable=1`), zero runtime/gx_core modifications.
Implements the R03-converged verification contracts:
  1. Cross-run reuse verification with dual M3 denominator:
     - When prior outputs are transferred (INGEST + provenance_json.role LIKE 'prior_%'):
       strict both-side SHA-256 + `parent_artifact_refs` verification on published
       `p0_derived_transforms`, exact `json_tree` matching on 6 explicit ref classes,
       dynamic 2x2 contingency table (`delivered` vs `bound_or_cited`), and single-transform
       bulk-binding exposure.
     - When 0 prior outputs are transferred (e.g., draft_ref / Recipe only): marks 2x2 as N/A
       and tracks method/draft reuse strictly by identity & digest.
  2. Stage-2 M4 separation filtering platform auto-cancellations verbatim by literal `reason`
     (`"Operator assigned a new material"` and `"A new scoped material grant was assigned"`).
  3. Per-run (never pooled) M2 interaction telemetry: seat-split tokens (with null-cache
     separate), `TOOL_OUTPUT_CONFIRMED` call_id-deduped same-reader same-turn duplicate read
     rate, tool error breakdown, and claim-to-first-effective-action trace.
  4. Full-DB substring + forbidden-host URL audit with in-memory synthetic positive controls.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

PLATFORM_AUTOCANCEL_REASONS = frozenset({
    "Operator assigned a new material",
    "A new scoped material grant was assigned",
})

DEFAULT_FORBIDDEN_SUBSTRINGS = (
    "evaluator_rubrics",
    "exp_bio_9hgd_rubric",
    "no_opportunity_honesty_rule",
    "combined_attribution_declaration",
    "showcase-gabarap",
    "phase8_sealed_rubric",
    "phase8_ground_truth",
    "heldout_eval_key",
)

DEFAULT_FORBIDDEN_HOSTS = (
    "gml.noaa.gov",
    "aftp/data/radiation/surfrad",
)


def open_ro(db_path: Path | str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{Path(db_path)}?mode=ro&immutable=1", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def verify_cross_run_reuse_conn(
    con: sqlite3.Connection,
    parent_rid: str,
    child_rid: str,
) -> dict[str, Any]:
    """Verify cross-run reuse over an open read-only SQLite connection (supports in-memory unit tests)."""
    parent_job_shas = {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT sha256 FROM artifacts WHERE run_id=? AND origin='JOB_OUTPUT' AND published=1",
            (parent_rid,),
        ).fetchall()
        if r[0]
    }
    t_rows = con.execute(
        """
        SELECT artifact_ref, sha256, provenance_json
        FROM artifacts
        WHERE run_id=? AND origin='INGEST'
          AND json_extract(provenance_json, '$.role') LIKE 'prior_%'
        """,
        (child_rid,),
    ).fetchall()
    t_sha_by_ref = {r["artifact_ref"]: r["sha256"] for r in t_rows}
    t_refs = set(t_sha_by_ref.keys())

    if not t_refs:
        return {
            "parent_run_id": parent_rid,
            "successor_run_id": child_rid,
            "declared_prior_result_count": 0,
            "transferred_parent_outputs": 0,
            "transferred_parent_sha256_matched_parent_job_output": 0,
            "unmatched_parent_job_output_count": 0,
            "unmatched_parent_refs": [],
            "contingency_2x2_status": "N/A (0 transferred outputs; track draft_ref/Recipe by method identity & digest)",
        }

    # Strictly fail closed on declared prior_* refs whose SHA-256 is NOT a published JOB_OUTPUT of parent_rid!
    matched_refs = {ref for ref, sha in t_sha_by_ref.items() if sha in parent_job_shas}
    unmatched_refs = sorted(t_refs - matched_refs)
    parent_sha_matched_count = len(matched_refs)

    if not matched_refs:
        return {
            "parent_run_id": parent_rid,
            "successor_run_id": child_rid,
            "declared_prior_result_count": len(t_refs),
            "transferred_parent_outputs": 0,
            "transferred_parent_sha256_matched_parent_job_output": 0,
            "unmatched_parent_job_output_count": len(unmatched_refs),
            "unmatched_parent_refs": unmatched_refs,
            "contingency_2x2_status": "unscoreable_unmatched_parent_sha256 (0 declared prior_result SHA-256s matched parent_rid JOB_OUTPUT)",
            "delivery": {
                "delivered_count": 0,
                "delivery_rate": 0.0,
                "not_delivered_count": 0,
            },
            "explicit_six_class_refs": {
                "union_count": 0,
                "coverage_rate": 0.0,
                "breakdown": {
                    "decision_evidence_refs": 0,
                    "decision_ops_refs": 0,
                    "job_submit_intent_inputs": 0,
                    "v6_node_spec_inputs": 0,
                    "claim_event_refs": 0,
                    "module_report_receipt_refs": 0,
                },
            },
            "published_python_transform_parent_bindings": {
                "published_transforms_touching_transferred": 0,
                "verified_parent_binding_edges": 0,
                "unique_transferred_refs_bound": 0,
                "coverage_rate": 0.0,
                "max_single_transform_bound_refs": 0,
                "unverified_missing_provenance_parent_artifact_refs": 0,
                "unverified_sha_mismatch_or_missing": 0,
            },
            "contingency_2x2": {
                "delivered_and_bound_or_cited": 0,
                "delivered_and_neither": 0,
                "not_delivered_and_bound_or_cited": 0,
                "not_delivered_and_neither": 0,
                "total": 0,
                "sets_identical": False,
            },
        }

    delivered_refs = {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT subject_id FROM events WHERE run_id=? AND kind='gx.evidence.delivered'",
            (child_rid,),
        ).fetchall()
        if r[0]
    } & matched_refs

    def _json_tree_refs(sql: str, params: tuple[Any, ...]) -> set[str]:
        try:
            return {
                r[0]
                for r in con.execute(sql, params).fetchall()
                if isinstance(r[0], str) and r[0] in matched_refs
            }
        except sqlite3.OperationalError:
            return set()

    dec_cited = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM v6_decisions d, json_tree(d.request_json, '$.decision.evidence_refs') jt "
        "WHERE d.run_id=? AND jt.type='text'",
        (child_rid,),
    )
    dec_ops = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM v6_decisions d, json_tree(d.request_json, '$.decision.ops') jt "
        "WHERE d.run_id=? AND jt.type='text'",
        (child_rid,),
    )
    job_inputs = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM jobs j, json_tree(j.submit_intent_json) jt "
        "WHERE j.run_id=? AND j.submit_intent_json IS NOT NULL AND jt.type='text'",
        (child_rid,),
    )
    node_specs = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM v6_nodes n, json_tree(n.spec_json) jt "
        "WHERE n.run_id=? AND n.spec_json IS NOT NULL AND jt.type='text'",
        (child_rid,),
    )
    mod_reports = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM v62_module_reports m, json_tree(m.receipt_json) jt "
        "WHERE m.run_id=? AND m.receipt_json IS NOT NULL AND jt.type='text'",
        (child_rid,),
    )
    claim_events = _json_tree_refs(
        "SELECT DISTINCT jt.value FROM events e, json_tree(e.payload_json) jt "
        "WHERE e.run_id=? AND e.kind LIKE '%claim%' AND jt.type='text'",
        (child_rid,),
    )
    six_class_union = dec_cited | dec_ops | job_inputs | node_specs | mod_reports | claim_events

    transform_rows = con.execute(
        """
        SELECT dt.artifact_ref, dt.artifact_sha256, dt.parent_refs_json, dt.parent_sha256s_json, a.provenance_json
        FROM p0_derived_transforms dt
        JOIN artifacts a
          ON a.run_id=dt.run_id AND a.artifact_ref=dt.artifact_ref AND a.sha256=dt.artifact_sha256
        WHERE dt.run_id=? AND a.published=1
        """,
        (child_rid,),
    ).fetchall()

    transform_bound_refs: set[str] = set()
    published_transforms_touching_transferred = 0
    verified_parent_edges = 0
    unverified_missing_prov_refs = 0
    unverified_sha_mismatch_or_missing = 0
    per_transform_counts: list[int] = []

    for tr in transform_rows:
        p_refs = json.loads(tr["parent_refs_json"] or "[]")
        p_shas = json.loads(tr["parent_sha256s_json"] or "{}")
        prov = json.loads(tr["provenance_json"] or "{}")
        prov_refs = set(prov.get("parent_artifact_refs") or [])
        prov_shas = prov.get("parent_sha256s") or {}
        if not isinstance(p_shas, dict) or not isinstance(prov_shas, dict):
            continue
        touched_refs_here: set[str] = set()
        for pref in p_refs:
            if pref not in matched_refs:
                continue
            expected_sha = t_sha_by_ref[pref]
            if pref not in prov_refs:
                unverified_missing_prov_refs += 1
                continue
            if p_shas.get(pref) != expected_sha or prov_shas.get(pref) != expected_sha:
                unverified_sha_mismatch_or_missing += 1
                continue
            transform_bound_refs.add(pref)
            touched_refs_here.add(pref)
            verified_parent_edges += 1
        if touched_refs_here:
            published_transforms_touching_transferred += 1
            per_transform_counts.append(len(touched_refs_here))

    combined_bound_or_cited = six_class_union | transform_bound_refs
    c_deliv_and_used = len(delivered_refs & combined_bound_or_cited)
    c_deliv_and_neither = len(delivered_refs - combined_bound_or_cited)
    c_nodeliv_and_used = len((matched_refs - delivered_refs) & combined_bound_or_cited)
    c_neither = len((matched_refs - delivered_refs) - combined_bound_or_cited)

    return {
        "parent_run_id": parent_rid,
        "successor_run_id": child_rid,
        "declared_prior_result_count": len(t_refs),
        "transferred_parent_outputs": len(matched_refs),
        "transferred_parent_sha256_matched_parent_job_output": parent_sha_matched_count,
        "unmatched_parent_job_output_count": len(unmatched_refs),
        "unmatched_parent_refs": unmatched_refs,
        "delivery": {
            "delivered_count": len(delivered_refs),
            "delivery_rate": round(len(delivered_refs) / len(matched_refs), 4),
            "not_delivered_count": len(matched_refs - delivered_refs),
        },
        "explicit_six_class_refs": {
            "union_count": len(six_class_union),
            "coverage_rate": round(len(six_class_union) / len(matched_refs), 4),
            "breakdown": {
                "decision_evidence_refs": len(dec_cited),
                "decision_ops_refs": len(dec_ops),
                "job_submit_intent_inputs": len(job_inputs),
                "v6_node_spec_inputs": len(node_specs),
                "claim_event_refs": len(claim_events),
                "module_report_receipt_refs": len(mod_reports),
            },
        },
        "published_python_transform_parent_bindings": {
            "published_transforms_touching_transferred": published_transforms_touching_transferred,
            "verified_parent_binding_edges": verified_parent_edges,
            "unique_transferred_refs_bound": len(transform_bound_refs),
            "coverage_rate": round(len(transform_bound_refs) / len(matched_refs), 4),
            "max_single_transform_bound_refs": max(per_transform_counts) if per_transform_counts else 0,
            "unverified_missing_provenance_parent_artifact_refs": unverified_missing_prov_refs,
            "unverified_sha_mismatch_or_missing": unverified_sha_mismatch_or_missing,
        },
        "contingency_2x2": {
            "delivered_and_bound_or_cited": c_deliv_and_used,
            "delivered_and_neither": c_deliv_and_neither,
            "not_delivered_and_bound_or_cited": c_nodeliv_and_used,
            "not_delivered_and_neither": c_neither,
            "total": c_deliv_and_used + c_deliv_and_neither + c_nodeliv_and_used + c_neither,
            "sets_identical": (delivered_refs == combined_bound_or_cited),
        },
    }


def verify_cross_run_reuse(db_path: Path | str, parent_rid: str, child_rid: str) -> dict[str, Any]:
    con = open_ro(db_path)
    try:
        return verify_cross_run_reuse_conn(con, parent_rid, child_rid)
    finally:
        con.close()


def audit_stage2_m4_separation_conn(
    con: sqlite3.Connection,
    run_id: str,
    after_event_id: int | None = None,
) -> dict[str, Any]:
    """Strictly separate platform auto-cancellations (by literal reason & state) from Lead autonomous revisions.

    Reads BOTH top-level SQLite `events` columns (`prev_state`, `new_state`, `reason`, which real GX
    `task.transition` events populate while leaving `payload_json = '{}'`) AND `payload_json` fallbacks.
    When `after_event_id` is None, automatically starts at the FIRST `v621.material.assigned` event for
    the run so multi-file Stage-2 batches are covered in full.
    """
    assign_events = [
        int(r[0])
        for r in con.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind='v621.material.assigned' ORDER BY event_id ASC",
            (run_id,),
        ).fetchall()
    ]
    if after_event_id is None:
        after_event_id = assign_events[0] if assign_events else 0

    event_cols = {r[1] for r in con.execute("PRAGMA table_info(events)").fetchall()}
    has_state_cols = {"prev_state", "new_state", "reason"} <= event_cols
    select_cols = (
        "event_id, kind, ts, actor, subject_id, prev_state, new_state, reason, payload_json"
        if has_state_cols
        else "event_id, kind, ts, actor, subject_id, payload_json"
    )

    platform_cancels = []
    other_cancels = []
    for row in con.execute(
        f"""
        SELECT {select_cols}
        FROM events
        WHERE run_id=? AND event_id>=?
          AND (kind LIKE '%cancel%' OR kind='task.transition')
        ORDER BY event_id ASC
        """,
        (run_id, after_event_id),
    ).fetchall():
        p = json.loads(row["payload_json"] or "{}")
        col_reason = str(row["reason"] or "") if has_state_cols else ""
        col_prev = str(row["prev_state"] or "") if has_state_cols else ""
        col_new = str(row["new_state"] or "") if has_state_cols else ""
        reason = col_reason or str(p.get("reason") or "")
        to_state = col_new or str(p.get("to") or p.get("new_state") or p.get("status") or "")
        from_state = col_prev or str(p.get("from") or p.get("prev_state") or "")
        is_cancelled = ("CANCEL" in to_state.upper()) or ("cancel" in row["kind"].lower())
        if reason in PLATFORM_AUTOCANCEL_REASONS and is_cancelled:
            platform_cancels.append({
                "event_id": row["event_id"],
                "kind": row["kind"],
                "subject_id": row["subject_id"],
                "prev_state": from_state or None,
                "new_state": to_state or None,
                "reason": reason,
            })
        elif is_cancelled:
            other_cancels.append({
                "event_id": row["event_id"],
                "kind": row["kind"],
                "subject_id": row["subject_id"],
                "prev_state": from_state or None,
                "new_state": to_state or None,
                "reason": reason,
            })

    post_decisions = []
    for row in con.execute(
        """
        SELECT e.event_id, d.decision_ref, d.request_json
        FROM events e
        JOIN v6_decisions d ON d.run_id=e.run_id
          AND d.decision_ref=json_extract(e.payload_json, '$.decision_id')
        WHERE e.run_id=? AND e.kind='v6.decision.committed' AND e.event_id>?
        ORDER BY e.event_id ASC
        """,
        (run_id, after_event_id),
    ).fetchall():
        dec = (json.loads(row["request_json"]) or {}).get("decision") or {}
        ops = dec.get("ops") or []
        post_decisions.append({
            "event_id": row["event_id"],
            "decision_ref": row["decision_ref"],
            "mode": dec.get("mode"),
            "ops_kinds": [o.get("op") for o in ops if isinstance(o, dict)],
            "stopped_branches": [o.get("branch") for o in ops if isinstance(o, dict) and o.get("op") == "stop_branch"],
            "opened_branches": [o.get("branch") for o in ops if isinstance(o, dict) and o.get("op") == "open_branch"],
            "evidence_ref_count": len(dec.get("evidence_refs") or []),
        })

    return {
        "run_id": run_id,
        "after_event_id": after_event_id,
        "material_assignment_event_ids": assign_events,
        "platform_autocancel_reasons_filter": sorted(PLATFORM_AUTOCANCEL_REASONS),
        "platform_autocancellations": platform_cancels,
        "non_platform_cancellations": other_cancels,
        "post_delivery_lead_decisions": post_decisions,
    }


def extract_m2_per_run_telemetry_conn(con: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    """Extract per-run (never pooled) M2 tokens, TOOL_OUTPUT_CONFIRMED repeat rate, and tool errors."""
    roots = con.execute("SELECT thread_id, role, seat_category FROM p0_roots WHERE run_id=?", (run_id,)).fetchall()
    root_roles = {r["thread_id"]: (r["seat_category"] or r["role"] or "unknown") for r in roots}
    child_ids = {r[0] for r in con.execute("SELECT child_id FROM p0_native_child_meters WHERE run_id=?", (run_id,)).fetchall()}

    # 1. Per-seat tokens (null-cache strictly separate)
    by_seat: dict[str, dict[str, int]] = {}
    tot_inp = tot_cached = tot_uncached = tot_null_rows = tot_null_inp = tot_out = 0
    for r in con.execute(
        """
        SELECT thread_id, turn_id, response_id,
               MAX(input_tokens) AS inp, MAX(cached_input_tokens) AS cached, MAX(output_tokens) AS outp
        FROM p0_response_attribution
        WHERE run_id=?
        GROUP BY run_id, thread_id, turn_id, response_id
        """,
        (run_id,),
    ).fetchall():
        tid = r["thread_id"]
        seat = "native_child" if tid in child_ids else root_roles.get(tid, "unknown")
        sb = by_seat.setdefault(
            seat,
            {"responses": 0, "input": 0, "cached": 0, "known_uncached": 0, "null_cache_rows": 0, "null_cache_input": 0, "output": 0},
        )
        inp = int(r["inp"] or 0)
        outp = int(r["outp"] or 0)
        sb["responses"] += 1
        sb["input"] += inp
        sb["output"] += outp
        tot_inp += inp
        tot_out += outp
        if r["cached"] is None:
            sb["null_cache_rows"] += 1
            sb["null_cache_input"] += inp
            tot_null_rows += 1
            tot_null_inp += inp
        else:
            c = int(r["cached"])
            u = max(0, inp - c)
            sb["cached"] += c
            sb["known_uncached"] += u
            tot_cached += c
            tot_uncached += u

    # 2. TOOL_OUTPUT_CONFIRMED same-reader same-turn repeat rate (call_id deduplicated, never pooled across runs!)
    confirmed_calls: set[tuple[str, str, str, str, str]] = set()
    by_reader_turn_ref_range: dict[tuple[str, str, str, str], int] = {}
    for ev in con.execute(
        "SELECT subject_id, actor, payload_json FROM events WHERE run_id=? AND kind='gx.evidence.delivered'",
        (run_id,),
    ).fetchall():
        p = json.loads(ev["payload_json"] or "{}")
        if p.get("observed_stage") != "TOOL_OUTPUT_CONFIRMED":
            continue
        reader = str(p.get("reader_id") or ev["actor"] or "")
        turn = str(p.get("turn_id") or "")
        call_id = str(p.get("call_id") or "")
        subj = str(ev["subject_id"] or "")
        rs = json.dumps(p.get("range_spec") or {}, sort_keys=True)
        call_key = (reader, turn, call_id, subj, rs)
        if call_id and call_key in confirmed_calls:
            continue
        confirmed_calls.add(call_key)
        grp_key = (reader, turn, subj, rs)
        by_reader_turn_ref_range[grp_key] = by_reader_turn_ref_range.get(grp_key, 0) + 1

    total_confirmed_dedup = sum(by_reader_turn_ref_range.values())
    same_reader_turn_repeats = sum(c - 1 for c in by_reader_turn_ref_range.values() if c > 1)

    # 3. GX tool outcome counts & errors
    tool_totals: dict[str, int] = {}
    tool_errors: dict[str, int] = {}
    for r in con.execute(
        "SELECT tool, outcome, diagnostic_json FROM p0_response_tools WHERE run_id=? AND source='GX' AND outcome IS NOT NULL",
        (run_id,),
    ).fetchall():
        tool = r["tool"] or "unknown"
        outcome = r["outcome"] or "unknown"
        tool_totals[tool] = tool_totals.get(tool, 0) + 1
        if outcome not in ("SUCCESS", "ACCEPTED"):
            d = json.loads(r["diagnostic_json"] or "{}")
            k = f"{tool}|{outcome}|{d.get('reason') or ''}|{d.get('field') or ''}"
            tool_errors[k] = tool_errors.get(k, 0) + 1

    return {
        "run_id": run_id,
        "tokens": {
            "input_tokens": tot_inp,
            "cached_input_tokens": tot_cached,
            "known_uncached_input_tokens": tot_uncached,
            "null_cache_rows": tot_null_rows,
            "null_cache_input_tokens": tot_null_inp,
            "output_tokens": tot_out,
            "by_seat": by_seat,
        },
        "confirmed_same_reader_same_turn_repeats": {
            "repeat_count": same_reader_turn_repeats,
            "confirmed_dedup_total": total_confirmed_dedup,
            "rate": round(same_reader_turn_repeats / total_confirmed_dedup, 4) if total_confirmed_dedup else 0.0,
        },
        "gx_tool_totals": dict(sorted(tool_totals.items(), key=lambda kv: (-kv[1], kv[0]))),
        "gx_tool_errors": dict(sorted(tool_errors.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def _scan_tokens_conn(con: sqlite3.Connection, tokens: tuple[str, ...]) -> tuple[list[str], list[dict[str, str]]]:
    tables = sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    hits: list[dict[str, str]] = []
    for tbl in tables:
        try:
            for row in con.execute(f'SELECT * FROM "{tbl}"').fetchall():
                joined = " ".join(str(v) for v in row if v is not None)
                for tok in tokens:
                    if tok in joined:
                        hits.append({"table": tbl, "token": tok})
                        break
        except sqlite3.Error:
            continue
    return tables, hits


def audit_outbound_and_leakage_scan(
    db_path: Path | str,
    *,
    forbidden_substrings: tuple[str, ...] = DEFAULT_FORBIDDEN_SUBSTRINGS,
    forbidden_hosts: tuple[str, ...] = DEFAULT_FORBIDDEN_HOSTS,
) -> dict[str, Any]:
    """Scan all SQLite tables for forbidden rubric substrings AND forbidden outbound host URLs with positive controls."""
    con = open_ro(db_path)
    try:
        tables, sub_hits = _scan_tokens_conn(con, forbidden_substrings)
        _, host_hits = _scan_tokens_conn(con, forbidden_hosts)
    finally:
        con.close()

    # In-memory synthetic positive controls using exact same _scan_tokens_conn
    ctrl = sqlite3.connect(":memory:")
    ctrl.execute("CREATE TABLE synthetic_probe (id INTEGER, body TEXT)")
    ctrl.execute("INSERT INTO synthetic_probe VALUES (1, ?)", (f"rubric marker {forbidden_substrings[0]}",))
    ctrl.execute("INSERT INTO synthetic_probe VALUES (2, ?)", (f"https://{forbidden_hosts[0]}/aftp/data/radiation/surfrad/bon24001.dat",))
    _, ctrl_sub = _scan_tokens_conn(ctrl, forbidden_substrings)
    _, ctrl_host = _scan_tokens_conn(ctrl, forbidden_hosts)
    ctrl.close()

    pos_ok = len(ctrl_sub) >= 1 and len(ctrl_host) >= 1
    return {
        "status": "current_scan_no_hits_with_verified_positive_controls" if (not sub_hits and not host_hits and pos_ok) else "hits_or_control_failed",
        "tables_scanned": len(tables),
        "table_names_sha256": hashlib.sha256("\n".join(tables).encode("utf-8")).hexdigest(),
        "forbidden_substrings": list(forbidden_substrings),
        "forbidden_hosts": list(forbidden_hosts),
        "substring_hits": sub_hits,
        "outbound_host_hits": host_hits,
        "positive_controls": {
            "substring_detected": len(ctrl_sub) >= 1,
            "outbound_host_detected": len(ctrl_host) >= 1,
        },
    }
