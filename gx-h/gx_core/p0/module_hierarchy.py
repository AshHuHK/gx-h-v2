"""Module hierarchy (L0 -> L1 Stage Leads -> L2 Consultation Workers), thread continuity, and child wakes."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain import clock, ids
from ..persistence import store

MAX_DELEGATION_DEPTH = 2
ROLE_STAGE_LEAD = "stage_lead"
ROLE_CONSULTATION_WORKER = "consultation_worker"

CONSULTATION_ORDINARY = "consultation"
CONSULTATION_CRITICAL = "critical_dependency"

EVENT_THREAD_RESUMED = "v62.module.thread_resumed"
EVENT_LEAD_THREAD_RESUMED = "v6.lead.thread_resumed"
EVENT_CHILD_REPORTED = "v62.module.child_reported"
EVENT_CHILD_ENDED = "v62.module.child_ended"
EVENT_COUNTEREVIDENCE_FLAGGED = "v62.counterevidence.flagged"

# Well-known deliverable stages (advisory metadata; arbitrary non-protein stages are equally valid).
KNOWN_DELIVERABLE_STAGES = (
    "macrocycle_design",
    "refolding",
    "evaluation",
    "literature_and_methods",
    "general_stage",
)


def has_tables(conn: sqlite3.Connection) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_module_hierarchy'"
        ).fetchone()
    )


def record_hierarchy(
    conn: sqlite3.Connection,
    *,
    module_instance_id: str,
    run_id: str,
    parent_module_instance_id: str | None = None,
    parent_scope: str = "run",
    depth: int = 1,
    module_role: str = ROLE_STAGE_LEAD,
    deliverable_stage: str | None = None,
    consultation_kind: str | None = None,
) -> None:
    if not has_tables(conn):
        return
    now = clock.now_iso()
    conn.execute(
        """INSERT INTO p0_module_hierarchy(
               module_instance_id, run_id, parent_module_instance_id, parent_scope,
               depth, module_role, deliverable_stage, consultation_kind, created_at, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(module_instance_id) DO UPDATE SET
               parent_module_instance_id=excluded.parent_module_instance_id,
               parent_scope=excluded.parent_scope,
               depth=excluded.depth,
               module_role=excluded.module_role,
               deliverable_stage=COALESCE(excluded.deliverable_stage, p0_module_hierarchy.deliverable_stage),
               consultation_kind=COALESCE(excluded.consultation_kind, p0_module_hierarchy.consultation_kind),
               updated_at=excluded.updated_at""",
        (
            module_instance_id,
            run_id,
            parent_module_instance_id,
            parent_scope,
            int(depth),
            module_role,
            deliverable_stage,
            consultation_kind,
            now,
            now,
        ),
    )


def get_hierarchy(conn: sqlite3.Connection, module_instance_id: str) -> dict[str, Any] | None:
    if not has_tables(conn):
        return None
    row = conn.execute(
        "SELECT * FROM p0_module_hierarchy WHERE module_instance_id=?",
        (module_instance_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def depth_of(conn: sqlite3.Connection, module_instance_id: str) -> int:
    row = get_hierarchy(conn, module_instance_id)
    if row is not None:
        return int(row["depth"])
    mod = conn.execute(
        "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
        (module_instance_id,),
    ).fetchone()
    if mod is not None:
        grant = json.loads(mod["grant_json"] or "{}")
        if isinstance(grant.get("depth"), int):
            return int(grant["depth"])
        if grant.get("parent_module_instance_id"):
            return 2
    return 1


def parent_of(conn: sqlite3.Connection, module_instance_id: str) -> str | None:
    row = get_hierarchy(conn, module_instance_id)
    if row is not None:
        return row["parent_module_instance_id"]
    mod = conn.execute(
        "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
        (module_instance_id,),
    ).fetchone()
    if mod is not None:
        grant = json.loads(mod["grant_json"] or "{}")
        parent_id = grant.get("parent_module_instance_id")
        if isinstance(parent_id, str) and parent_id:
            return parent_id
    return None


def is_consultation_worker(conn: sqlite3.Connection, module_instance_id: str) -> bool:
    row = get_hierarchy(conn, module_instance_id)
    if row is not None:
        return int(row["depth"]) >= 2 or row["module_role"] == ROLE_CONSULTATION_WORKER
    return depth_of(conn, module_instance_id) >= 2


def is_ordinary_consultation(conn: sqlite3.Connection, module_instance_id: str) -> bool:
    """True for lightweight L2 consultation workers whose ordinary completion does not need L0 countersignature."""
    if not is_consultation_worker(conn, module_instance_id):
        return False
    row = get_hierarchy(conn, module_instance_id)
    if row is not None and row.get("consultation_kind") == CONSULTATION_CRITICAL:
        return False
    return True


def children_of(
    conn: sqlite3.Connection,
    run_id: str,
    parent_module_instance_id: str,
    *,
    only_open: bool = False,
) -> list[dict[str, Any]]:
    if not has_tables(conn):
        return []
    sql = (
        "SELECT m.*, h.parent_module_instance_id, h.parent_scope, h.depth, h.module_role, "
        "h.deliverable_stage, h.consultation_kind "
        "FROM p0_module_hierarchy h JOIN v62_modules m USING(module_instance_id) "
        "WHERE h.run_id=? AND h.parent_module_instance_id=?"
    )
    params: list[Any] = [run_id, parent_module_instance_id]
    if only_open:
        sql += " AND m.status='OPEN'"
    sql += " ORDER BY m.rowid"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def open_children(conn: sqlite3.Connection, run_id: str, parent_module_instance_id: str) -> list[dict[str, Any]]:
    return children_of(conn, run_id, parent_module_instance_id, only_open=True)


def all_descendants(conn: sqlite3.Connection, run_id: str, parent_module_instance_id: str) -> list[dict[str, Any]]:
    """Return descendants in bottom-up order (deepest first) for safe cascading cancel/release."""
    direct = children_of(conn, run_id, parent_module_instance_id)
    out: list[dict[str, Any]] = []
    for child in direct:
        out.extend(all_descendants(conn, run_id, child["module_instance_id"]))
        out.append(child)
    return out


def module_instance_from_scope(scope: str | None) -> str | None:
    if isinstance(scope, str) and scope.startswith("module:"):
        mid = scope.removeprefix("module:")
        return mid if mid else None
    return None


def record_thread_binding(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    scope: str | None,
    thread_id: str | None,
    pool_id: str | None = None,
    root_key: str | None = None,
) -> None:
    mid = module_instance_from_scope(scope)
    if not mid or not thread_id or not has_tables(conn):
        return
    exists = conn.execute(
        "SELECT 1 FROM v62_modules WHERE run_id=? AND module_instance_id=?",
        (run_id, mid),
    ).fetchone()
    if exists is None:
        return
    now = clock.now_iso()
    row = conn.execute(
        "SELECT 1 FROM p0_module_hierarchy WHERE module_instance_id=?", (mid,)
    ).fetchone()
    if row is None:
        record_hierarchy(
            conn,
            module_instance_id=mid,
            run_id=run_id,
            parent_module_instance_id=None,
            parent_scope="run",
            depth=1,
            module_role=ROLE_STAGE_LEAD,
        )
    conn.execute(
        "UPDATE p0_module_hierarchy SET last_thread_id=?, last_pool_id=COALESCE(?, last_pool_id), "
        "last_root_key=COALESCE(?, last_root_key), updated_at=? WHERE module_instance_id=?",
        (thread_id, pool_id, root_key, now, mid),
    )


def save_previous_root_snapshot(
    conn: sqlite3.Connection,
    module_instance_id: str,
    snapshot: dict[str, Any],
) -> None:
    if not has_tables(conn):
        return
    now = clock.now_iso()
    conn.execute(
        "UPDATE p0_module_hierarchy SET previous_root_json=?, updated_at=? WHERE module_instance_id=?",
        (ids.canonical_json(snapshot), now, module_instance_id),
    )


def load_previous_root_snapshot(conn: sqlite3.Connection, module_instance_id: str) -> dict[str, Any]:
    if not has_tables(conn):
        return {}
    row = conn.execute(
        "SELECT previous_root_json FROM p0_module_hierarchy WHERE module_instance_id=?",
        (module_instance_id,),
    ).fetchone()
    if row and row["previous_root_json"]:
        try:
            data = json.loads(row["previous_root_json"])
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return {}


def _resumable_terminal_state(conn: sqlite3.Connection, tid: str) -> tuple[bool, dict[str, Any] | None]:
    """Check whether a thread's terminal/settlement state allows safe same-thread continuation.

    - Any thread with a 'sending' delivery or HELD reservation is NOT yet idle/resumable.
    - No terminal row (interrupted or paused for guidance): resumable once settled.
    - Terminal row with reason='GX_ACCEPTED' whose previous turn has fully terminated: resumable.
    - Terminal row with GX_REPAIR_LIMIT or GX_TERMINAL_REJECTED: NEVER resumable.
    """
    if conn.execute(
        "SELECT 1 FROM p0_root_deliveries WHERE thread_id=? AND state='sending' LIMIT 1",
        (tid,),
    ).fetchone():
        return False, None
    if conn.execute(
        "SELECT 1 FROM p0_root_deliveries d JOIN budget_reservations r USING(reservation_ref) "
        "WHERE d.thread_id=? AND r.status='HELD' LIMIT 1",
        (tid,),
    ).fetchone():
        return False, None
    term = conn.execute("SELECT * FROM p0_root_terminals WHERE thread_id=?", (tid,)).fetchone()
    if term is None:
        return True, None
    if term["reason"] != "GX_ACCEPTED":
        return False, None
    usage = conn.execute(
        "SELECT terminal_status FROM p0_root_turn_usage WHERE thread_id=? AND turn_id=?",
        (tid, term["turn_id"]),
    ).fetchone()
    if usage is None or not usage["terminal_status"]:
        return False, None
    return True, dict(term)


def latest_task_attempt_delivery(
    conn: sqlite3.Connection,
    run_id: str,
    task_id: str,
) -> dict[str, Any] | None:
    """Return the latest actual attempt delivery binding for `task_id`, immune to in-place p0_roots rebinding.

    Uses `p0_root_deliveries` joined with `events(gx.native_input.assigned)` (exact parity with
    `root_delivery.turn_ownership`), falling back to `p0_roots` ordered by `attempt DESC, rowid DESC`
    only when no assignment event exists (e.g. minimal unit-test fixtures).
    """
    has_deliveries = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_root_deliveries'"
    ).fetchone()
    has_events = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
    ).fetchone()
    if has_deliveries and has_events:
        row = conn.execute(
            """SELECT d.thread_id, d.turn_id, d.event_id, d.state AS delivery_state, d.reservation_ref,
                      CAST(json_extract(e.payload_json, '$.attempt') AS INTEGER) AS attempt,
                      json_extract(e.payload_json, '$.pool_id') AS pool_id,
                      e.event_id AS assigned_event_id
               FROM p0_root_deliveries d
               JOIN events e
                 ON e.run_id = d.run_id
                AND e.subject_kind = 'native_input'
                AND e.subject_id = d.event_id
                AND e.kind = 'gx.native_input.assigned'
                AND e.actor = d.thread_id
               WHERE d.run_id = ?
                 AND d.method = 'turn/start'
                 AND json_extract(e.payload_json, '$.task_id') = ?
               ORDER BY COALESCE(CAST(json_extract(e.payload_json, '$.attempt') AS INTEGER), 0) DESC,
                        e.event_id DESC
               LIMIT 1""",
            (run_id, task_id),
        ).fetchone()
        if row is not None and row["thread_id"]:
            return dict(row)
    has_pool_col = any(
        r["name"] == "pool_id" for r in conn.execute("PRAGMA table_info(p0_roots)").fetchall()
    )
    pool_sel = "pool_id" if has_pool_col else "NULL AS pool_id"
    rrow = conn.execute(
        f"SELECT thread_id, attempt, {pool_sel}, root_key FROM p0_roots "
        "WHERE run_id=? AND task_id=? AND thread_id IS NOT NULL AND state<>'archived_main' "
        "ORDER BY attempt DESC, rowid DESC LIMIT 1",
        (run_id, task_id),
    ).fetchone()
    if rrow is not None and rrow["thread_id"]:
        return {
            "thread_id": rrow["thread_id"],
            "turn_id": None,
            "event_id": None,
            "delivery_state": None,
            "reservation_ref": None,
            "attempt": rrow["attempt"],
            "pool_id": rrow["pool_id"],
            "assigned_event_id": None,
        }
    return None


def last_resumable_thread_for_scope(
    conn: sqlite3.Connection,
    run_id: str,
    scope: str,
    *,
    expected_pool_id: str | None = None,
    goal_version: int | None = None,
    exclude_task_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent idle, non-broken thread for a Run Lead ('run') or module scope."""
    mid = module_instance_from_scope(scope)
    if mid is not None:
        return last_resumable_thread(
            conn, run_id, mid, expected_pool_id=expected_pool_id, exclude_task_id=exclude_task_id
        )
    has_pool_col = any(
        r["name"] == "pool_id" for r in conn.execute("PRAGMA table_info(p0_roots)").fetchall()
    )
    pool_sel = "r.pool_id" if has_pool_col else "NULL AS pool_id"
    params: list[Any] = [run_id, scope]
    gv_clause = ""
    if goal_version is not None:
        gv_clause = " AND d.goal_version=?"
        params.append(int(goal_version))
    ex_clause = ""
    if exclude_task_id:
        ex_clause = " AND r.task_id<>?"
        params.append(exclude_task_id)
    rrow = conn.execute(
        f"SELECT r.root_key, r.thread_id, r.state, r.task_id, r.lease_id, r.wait_job_id, {pool_sel} "
        "FROM p0_roots r JOIN v6_decision_tasks d ON d.run_id=r.run_id AND d.task_id=r.task_id "
        f"WHERE r.run_id=? AND d.scope=? AND r.thread_id IS NOT NULL AND r.state<>'archived_main'{gv_clause}{ex_clause} "
        "ORDER BY r.rowid DESC LIMIT 1",
        params,
    ).fetchone()
    if rrow is None or not rrow["thread_id"]:
        return None
    tid = rrow["thread_id"]
    pool_id = rrow["pool_id"]
    if expected_pool_id and pool_id and pool_id != expected_pool_id:
        return None
    if rrow["wait_job_id"]:
        return None
    ok_term, prev_term = _resumable_terminal_state(conn, tid)
    if not ok_term:
        return None
    if rrow["lease_id"]:
        live_lease = conn.execute(
            "SELECT 1 FROM leases l JOIN tasks t ON t.task_id=l.task_id "
            "WHERE l.lease_id=? AND l.released_at IS NULL AND t.status IN ('CLAIMED','RUNNING')"
            + (" AND t.task_id<>?" if exclude_task_id else ""),
            (rrow["lease_id"], exclude_task_id) if exclude_task_id else (rrow["lease_id"],),
        ).fetchone()
        if live_lease is not None:
            return None
    return {
        "thread_id": tid,
        "pool_id": pool_id,
        "root_key": rrow["root_key"],
        "previous_task_id": rrow["task_id"],
        **({"prev_terminal": prev_term} if prev_term is not None else {}),
    }


def last_resumable_thread(
    conn: sqlite3.Connection,
    run_id: str,
    module_instance_id: str,
    *,
    expected_pool_id: str | None = None,
    exclude_task_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the module's most recent live, resumable thread suitable for in-place thread/resume."""
    scope = f"module:{module_instance_id}"
    candidate_tid = None
    candidate_pool = None
    candidate_root_key = None
    if has_tables(conn):
        hrow = conn.execute(
            "SELECT last_thread_id, last_pool_id, last_root_key FROM p0_module_hierarchy "
            "WHERE run_id=? AND module_instance_id=?",
            (run_id, module_instance_id),
        ).fetchone()
        if hrow and hrow["last_thread_id"]:
            candidate_tid = hrow["last_thread_id"]
            candidate_pool = hrow["last_pool_id"]
            candidate_root_key = hrow["last_root_key"]

    has_pool_col = any(
        r["name"] == "pool_id" for r in conn.execute("PRAGMA table_info(p0_roots)").fetchall()
    )
    pool_sel = "r.pool_id" if has_pool_col else "NULL AS pool_id"
    if candidate_tid:
        rrow = conn.execute(
            f"SELECT r.root_key, r.thread_id, r.state, r.task_id, r.lease_id, r.wait_job_id, {pool_sel} "
            "FROM p0_roots r WHERE r.run_id=? AND r.thread_id=? AND r.state<>'archived_main'",
            (run_id, candidate_tid),
        ).fetchone()
    else:
        rrow = conn.execute(
            f"SELECT r.root_key, r.thread_id, r.state, r.task_id, r.lease_id, r.wait_job_id, {pool_sel} "
            "FROM p0_roots r JOIN v6_decision_tasks d ON d.run_id=r.run_id AND d.task_id=r.task_id "
            "WHERE r.run_id=? AND d.scope=? AND r.thread_id IS NOT NULL AND r.state<>'archived_main' "
            "ORDER BY r.rowid DESC LIMIT 1",
            (run_id, scope),
        ).fetchone()
    if rrow is None or not rrow["thread_id"]:
        return None
    tid = rrow["thread_id"]
    pool_id = rrow["pool_id"] or candidate_pool
    if expected_pool_id and pool_id and pool_id != expected_pool_id:
        return None
    if rrow["wait_job_id"]:
        return None
    ok_term, prev_term = _resumable_terminal_state(conn, tid)
    if not ok_term:
        return None
    # Never hijack a thread whose lease is still unreleased on a live claimed/running task.
    if rrow["lease_id"]:
        live_lease = conn.execute(
            "SELECT 1 FROM leases l JOIN tasks t ON t.task_id=l.task_id "
            "WHERE l.lease_id=? AND l.released_at IS NULL AND t.status IN ('CLAIMED','RUNNING')"
            + (" AND t.task_id<>?" if exclude_task_id else ""),
            (rrow["lease_id"], exclude_task_id) if exclude_task_id else (rrow["lease_id"],),
        ).fetchone()
        if live_lease is not None:
            return None
    return {
        "thread_id": tid,
        "pool_id": pool_id,
        "root_key": rrow["root_key"] or candidate_root_key,
        "previous_task_id": rrow["task_id"],
        **({"prev_terminal": prev_term} if prev_term is not None else {}),
    }


def record_lead_thread_resumed(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    scope: str,
    task_id: str,
    attempt: int,
    continuation_mode: str,
    thread_id: str,
    original_thread_id: str | None = None,
    pool_id: str | None = None,
    fallback_reason: str | None = None,
) -> int | None:
    """Idempotently record how Run Lead (or a non-module scope) continued across wakes, per target binding."""
    payload: dict[str, Any] = {
        "scope": scope,
        "task_id": task_id,
        "attempt": int(attempt),
        "continuation_mode": continuation_mode,
        "thread_id": thread_id,
    }
    if original_thread_id:
        payload["original_thread_id"] = original_thread_id
    if pool_id:
        payload["pool_id"] = pool_id
    if fallback_reason:
        payload["fallback_reason"] = fallback_reason
    with store.transaction(
        conn, transaction_owner="ModuleHierarchy", operation="record_lead_thread_resumed", run_id=run_id
    ) as tx:
        existing = tx.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=? "
            "AND json_extract(payload_json,'$.task_id')=? AND json_extract(payload_json,'$.attempt')=? "
            "AND json_extract(payload_json,'$.thread_id')=? AND json_extract(payload_json,'$.continuation_mode')=? "
            "ORDER BY event_id DESC LIMIT 1",
            (run_id, EVENT_LEAD_THREAD_RESUMED, scope, task_id, int(attempt), thread_id, continuation_mode),
        ).fetchone()
        if existing is not None:
            return int(existing["event_id"])
        return store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_LEAD_THREAD_RESUMED,
            actor="gx:lead",
            subject_kind="run",
            subject_id=scope,
            payload=payload,
            evidence_level="EXECUTION_OBSERVED",
        )


def project_continuity_readability(
    conn: sqlite3.Connection,
    run_id: str,
    continuity: dict[str, Any],
    *,
    authorized_refs: set[str] | frozenset[str] | None = None,
    proof_only_refs: set[str] | frozenset[str] | None = None,
    can_read_artifacts: bool = True,
) -> dict[str, Any]:
    """Pure presentation projection separating archival historical citations from currently readable refs.

    Never expands authorization or inspects unauthorized artifacts: partitions only refs already
    present in ``continuity`` against the caller's own ``authorized_refs`` minus proof-only receipts,
    and removes duplicate rationale prose when ``decision_rationale_and_evidence`` repeats the latest
    ``prior_decisions`` entry.
    """
    if not isinstance(continuity, dict):
        return continuity
    out = dict(continuity)

    # 1. Deduplicate latest decision rationale when decision_rationale_and_evidence repeats prior_decisions[-1].
    latest = out.get("decision_rationale_and_evidence")
    latest_ref = latest.get("decision_ref") if isinstance(latest, dict) else None
    raw_prior = out.get("prior_decisions")
    if isinstance(raw_prior, list):
        new_prior = []
        for idx, item in enumerate(raw_prior):
            if not isinstance(item, dict):
                new_prior.append(item)
                continue
            copy_item = dict(item)
            if idx == len(raw_prior) - 1 and latest_ref and copy_item.get("decision_ref") == latest_ref:
                copy_item.pop("rationale", None)
            new_prior.append(copy_item)
        out["prior_decisions"] = new_prior

    if authorized_refs is None:
        return out

    if proof_only_refs is None:
        proof_only_set: set[str] = set()
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_sci_verification_receipts'"
        ).fetchone():
            proof_only_set = {
                r[0]
                for r in conn.execute(
                    "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts "
                    "WHERE run_id=? AND receipt_artifact_ref IS NOT NULL",
                    (run_id,),
                ).fetchall()
            }
    else:
        proof_only_set = set(proof_only_refs)

    readable_set = set(authorized_refs) - proof_only_set
    has_historical_only = False

    def _partition_ev(obj: dict[str, Any]) -> dict[str, Any]:
        nonlocal has_historical_only
        ev = obj.get("evidence_refs")
        hist_existing = list(obj.get("historical_evidence_refs") or ())
        if not isinstance(ev, list) and not hist_existing:
            return obj
        combined = list(dict.fromkeys([*(ev or ()), *hist_existing]))
        readable_now = [r for r in combined if isinstance(r, str) and r in readable_set]
        hist_only = [r for r in combined if isinstance(r, str) and r not in readable_set]
        updated = dict(obj)
        if readable_now:
            updated["evidence_refs"] = readable_now
        elif hist_only:
            updated.pop("evidence_refs", None)
        else:
            updated["evidence_refs"] = []
        if hist_only:
            updated["historical_evidence_refs"] = hist_only
            has_historical_only = True
        else:
            updated.pop("historical_evidence_refs", None)
        return updated

    if isinstance(out.get("prior_decisions"), list):
        partitioned_prior = []
        for item in out["prior_decisions"]:
            if isinstance(item, dict):
                if isinstance(item.get("decision_ref"), str) and item["decision_ref"] not in readable_set:
                    has_historical_only = True
                partitioned_prior.append(_partition_ev(item))
            else:
                partitioned_prior.append(item)
        out["prior_decisions"] = partitioned_prior

    if isinstance(latest, dict):
        if isinstance(latest.get("decision_ref"), str) and latest["decision_ref"] not in readable_set:
            has_historical_only = True
        out["decision_rationale_and_evidence"] = _partition_ev(latest)

    # Filter module_report_gap items strictly to released report_refs readable right now
    if isinstance(out.get("open_questions_to_verify"), list):
        out["open_questions_to_verify"] = [
            item for item in out["open_questions_to_verify"]
            if not (
                isinstance(item, dict)
                and item.get("kind") == "module_report_gap"
                and (not isinstance(item.get("report_ref"), str) or item["report_ref"] not in readable_set)
            )
        ]

    # Filter authorized_read_hints strictly to refs readable right now (never proof-only, out-of-scope, or when tool absent).
    if not can_read_artifacts:
        out.pop("authorized_read_hints", None)
    elif isinstance(out.get("authorized_read_hints"), list):
        filtered_hints = [
            h for h in out["authorized_read_hints"]
            if isinstance(h, dict) and isinstance(h.get("ref"), str) and h["ref"] in readable_set
        ]
        if filtered_hints:
            out["authorized_read_hints"] = filtered_hints
        else:
            out.pop("authorized_read_hints", None)

    if has_historical_only:
        out["readability_note"] = (
            "decision_ref and historical_evidence_refs are archival provenance only and do not grant "
            "read access. authorized_read_hints and authorized_read_locators list only a subset of "
            "readable refs; other authorized originals in this task remain readable via gx_read_artifact as needed."
            if can_read_artifacts
            else "decision_ref and historical_evidence_refs are archival provenance only and do not grant read access."
        )
    else:
        out.pop("readability_note", None)
    return out


def reconstruct_continuity_context(
    conn: sqlite3.Connection,
    run_id: str,
    scope: str,
    *,
    goal_version: int | None = None,
    through_cursor: int | None = None,
    excluded_branch_ids: set[str] | frozenset[str] | None = None,
    authorized_refs: set[str] | frozenset[str] | None = None,
    can_read_artifacts: bool = True,
) -> dict[str, Any]:
    """Reconstruct the four continuity items from durable SQLite records when resuming or switching threads:
    1. prior_decisions (what was decided / modified / excluded)
    2. decision_rationale_and_evidence (why it was decided & cited refs)
    3. open_questions_to_verify (pending jobs by job_id, open modules, gaps, unresolved questions)
    4. newly_arrived_answers (newly settled jobs by job_id, short answers, guidance replies, counterevidence)
    """
    from . import v62_native, v62_reports

    mid = module_instance_from_scope(scope)
    mod_row = (
        conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
            (run_id, mid),
        ).fetchone()
        if mid
        else None
    )
    branch_id = mod_row["branch_id"] if mod_row is not None else None

    # 1 & 2: Prior accepted decisions and their rationale/evidence in this scope.
    dec_params: list[Any] = [run_id, scope]
    gv_sql = ""
    if goal_version is not None:
        gv_sql = " AND t.goal_version=?"
        dec_params.append(int(goal_version))
    dec_rows = conn.execute(
        "SELECT d.decision_ref, d.request_json, d.receipt_json, c.event_cursor "
        "FROM v6_decisions d JOIN v6_decision_tasks t USING(task_id) "
        "JOIN research_contexts c ON c.context_ref=t.context_ref "
        f"WHERE d.run_id=? AND t.scope=?{gv_sql} ORDER BY d.rowid DESC LIMIT 5",
        dec_params,
    ).fetchall()
    prior_decisions: list[dict[str, Any]] = []
    latest_cursor = 0
    latest_rationale: dict[str, Any] = {}
    for idx, drow in enumerate(reversed(dec_rows)):
        try:
            req = json.loads(drow["request_json"] or "{}")
            rec = json.loads(drow["receipt_json"] or "{}")
        except ValueError:
            continue
        body = req.get("decision") if isinstance(req.get("decision"), dict) else {}
        ops = body.get("ops") or []
        ops_summary = []
        for op in ops[:8]:
            if not isinstance(op, dict):
                continue
            item = {"op": op.get("op")}
            for k in ("branch", "node", "capability", "reason", "question"):
                if op.get(k):
                    val = str(op[k])
                    item[k] = val if len(val) <= 160 else val[:157] + "..."
            ops_summary.append(item)
        rat = str(body.get("rationale") or "").strip()
        ev_refs = list(body.get("evidence_refs") or ())[:12]
        entry = {
            "decision_ref": drow["decision_ref"],
            "outcome": rec.get("outcome"),
            "event_cursor": int(drow["event_cursor"] or 0),
            "rationale": rat if len(rat) <= 400 else rat[:397] + "...",
            "evidence_refs": ev_refs,
            "ops_summary": ops_summary,
        }
        prior_decisions.append(entry)
        if int(drow["event_cursor"] or 0) > latest_cursor:
            latest_cursor = int(drow["event_cursor"] or 0)
        if idx == len(dec_rows) - 1:
            latest_rationale = {
                "decision_ref": drow["decision_ref"],
                "rationale": rat if len(rat) <= 800 else rat[:797] + "...",
                "evidence_refs": ev_refs,
            }
    if mid and not latest_rationale:
        ops_rec = v62_native.operation_receipts(conn, run_id, mid)
        if ops_rec:
            latest_rationale = {
                "recent_operations": [
                    {
                        "tool": op.get("tool"),
                        "source_refs": list(op.get("source_refs") or ())[:4],
                        "artifact_refs": list(op.get("artifact_refs") or ())[:4],
                    }
                    for op in ops_rec[-6:]
                ]
            }

    # 3: Open questions to verify (strictly aligned with the formal brief's visibility scope:
    #    Run Lead NEVER sees unpublished private/isolated module job questions, parameters, or results).
    from . import v62_lead
    hidden_branches = (
        set(excluded_branch_ids)
        if excluded_branch_ids is not None
        else (v62_lead.branch_ids(conn, run_id) if not mid and not branch_id else set())
    )
    open_questions: list[dict[str, Any]] = []
    if branch_id:
        active_nodes = conn.execute(
            "SELECT node_id, branch_id, job_id, status, spec_json FROM v6_nodes "
            "WHERE run_id=? AND branch_id=? AND status IN ('PENDING','RUNNING','CANCEL_REQUESTED') ORDER BY rowid",
            (run_id, branch_id),
        ).fetchall()
    else:
        active_nodes = conn.execute(
            "SELECT node_id, branch_id, job_id, status, spec_json FROM v6_nodes "
            "WHERE run_id=? AND status IN ('PENDING','RUNNING','CANCEL_REQUESTED') ORDER BY rowid",
            (run_id,),
        ).fetchall()
    in_flight_added = 0
    for nrow in active_nodes:
        if hidden_branches and nrow["branch_id"] in hidden_branches:
            continue
        if not branch_id and in_flight_added >= 12:
            break
        spec = json.loads(nrow["spec_json"] or "{}")
        open_questions.append({
            "kind": "in_flight_job",
            "node_id": nrow["node_id"],
            "job_id": nrow["job_id"],
            "status": nrow["status"],
            "capability": spec.get("capability"),
            "question": spec.get("question"),
        })
        in_flight_added += 1
    if mid:
        for child in open_children(conn, run_id, mid):
            open_questions.append({
                "kind": "open_consultation",
                "module_instance_id": child["module_instance_id"],
                "question": child["focus"],
                "status": child["status"],
            })
    else:
        hier_filter = (
            " AND NOT EXISTS (SELECT 1 FROM p0_module_hierarchy h "
            "WHERE h.module_instance_id=v62_modules.module_instance_id AND h.depth>=2)"
            if has_tables(conn) else ""
        )
        open_mod_rows = conn.execute(
            "SELECT module_instance_id, focus, expected_delivery, status, grant_json FROM v62_modules "
            "WHERE run_id=? AND status='OPEN'"
            + (" AND goal_version=?" if goal_version is not None else "")
            + hier_filter
            + " ORDER BY rowid LIMIT 12",
            (run_id, int(goal_version)) if goal_version is not None else (run_id,),
        ).fetchall()
        for m in open_mod_rows:
            grant = json.loads(m["grant_json"] or "{}")
            if grant.get("communication") == "isolated":
                open_questions.append({
                    "kind": "open_module",
                    "module_instance_id": m["module_instance_id"],
                    "status": m["status"],
                    "communication": "isolated",
                })
            else:
                open_questions.append({
                    "kind": "open_module",
                    "module_instance_id": m["module_instance_id"],
                    "question": m["focus"],
                    "expected_delivery": m["expected_delivery"],
                })
    # Open gaps from recent decisions/reports
    if not mid:
        for grow in conn.execute(
            "SELECT gap_ref, description FROM v621_gaps WHERE run_id=? AND status='OPEN' ORDER BY rowid DESC LIMIT 6",
            (run_id,),
        ).fetchall() if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v621_gaps'"
        ).fetchone() else ():
            open_questions.append({
                "kind": "open_gap",
                "gap_ref": grow["gap_ref"],
                "description": grow["description"],
            })

    # Released, visible, non-superseded module report gaps surfaced into open_questions_to_verify
    # with mandatory attribution (report_ref, author_kind, evidence_status=AUTHOR_INTERPRETATION).
    # When a report has pending_endpoints (v623 bundle with verified_metrics), emit ONLY an attributed
    # locator/count entry — zero raw prose — preserving anti-laundering protection.
    cursor_bound = through_cursor if through_cursor is not None else int(
        conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
    )
    if not mid:
        from ..artifacts import ArtifactService
        _art_svc = ArtifactService(conn)
        _seen_gap_keys: set[tuple[str, str]] = set()
        _mod_gaps_added = 0
        _max_mod_gaps = 6
        _released_mod_rows = list(v62_reports._released_rows(conn, run_id, cursor_bound))
        for rrow in reversed(_released_mod_rows):
            if _mod_gaps_added >= _max_mod_gaps:
                break
            rref = rrow["report_ref"]
            if not isinstance(rref, str) or not rref:
                continue
            if authorized_refs is not None and rref not in authorized_refs:
                continue
            if goal_version is not None:
                m_gv = conn.execute(
                    "SELECT goal_version, status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                    (run_id, rrow["module_instance_id"]),
                ).fetchone()
                if m_gv is not None and m_gv["goal_version"] is not None and int(m_gv["goal_version"]) != int(goal_version):
                    continue
                if m_gv is not None and m_gv["status"] in ("CANCELLED", "STALE", "SUPERSEDED"):
                    continue
            try:
                bundle = _art_svc.read_json(rref)
            except Exception:
                continue
            if not isinstance(bundle, dict):
                continue
            raw_gaps = [g.strip() for g in (bundle.get("gaps") or ()) if isinstance(g, str) and g.strip()]
            if not raw_gaps:
                continue
            author_kind = ((bundle.get("author") or {}).get("kind") if isinstance(bundle.get("author"), dict) else None) or "MODULE"
            gaps_attr = bundle.get("gaps_attribution") if isinstance(bundle.get("gaps_attribution"), str) and bundle.get("gaps_attribution") else "AUTHOR_INTERPRETATION"
            pending_ep = (
                bundle.get("schema") == "gx.v623.module_report_bundle.1"
                and bool(bundle.get("verified_metrics"))
            )
            if pending_ep:
                dkey = (rref, "__pending_endpoints__")
                if dkey in _seen_gap_keys:
                    continue
                _seen_gap_keys.add(dkey)
                open_questions.append({
                    "kind": "module_report_gap",
                    "module_instance_id": rrow["module_instance_id"],
                    "report_ref": rref,
                    "author_kind": author_kind,
                    "evidence_status": "AUTHOR_INTERPRETATION",
                    "gaps_attribution": gaps_attr,
                    "gaps_count": len(raw_gaps),
                    "pending_endpoints": True,
                })
                _mod_gaps_added += 1
            else:
                per_rep = 0
                for gtxt in raw_gaps:
                    if _mod_gaps_added >= _max_mod_gaps or per_rep >= 2:
                        break
                    dkey = (rref, gtxt)
                    if dkey in _seen_gap_keys:
                        continue
                    _seen_gap_keys.add(dkey)
                    excerpt = gtxt if len(gtxt) <= 200 else gtxt[:197] + "..."
                    open_questions.append({
                        "kind": "module_report_gap",
                        "module_instance_id": rrow["module_instance_id"],
                        "report_ref": rref,
                        "author_kind": author_kind,
                        "evidence_status": "AUTHOR_INTERPRETATION",
                        "gaps_attribution": gaps_attr,
                        "description": excerpt,
                    })
                    _mod_gaps_added += 1
                    per_rep += 1

    # 4: Newly arrived answers (settled jobs with original job_id, short answers, guidance replies, counterevidence)
    newly_arrived: list[dict[str, Any]] = []
    node_ev_rows = conn.execute(
        "SELECT event_id, subject_id, payload_json FROM events "
        "WHERE run_id=? AND kind='v6.node.settled' AND event_id>? AND event_id<=? ORDER BY event_id",
        (run_id, latest_cursor, cursor_bound),
    ).fetchall()
    for erow in node_ev_rows:
        p = json.loads(erow["payload_json"] or "{}")
        if branch_id and p.get("branch_id") != branch_id:
            continue
        if hidden_branches and p.get("branch_id") in hidden_branches:
            continue
        newly_arrived.append({
            "kind": "settled_job",
            "event_id": erow["event_id"],
            "node_id": p.get("node_id") or erow["subject_id"],
            "job_id": p.get("job_id"),
            "status": p.get("status"),
            "result_ref": p.get("result_ref"),
            **({"failure": p["failure"]} if p.get("failure") else {}),
        })
    if mid:
        for child_rep in child_report_summaries(conn, run_id, mid):
            if int(child_rep.get("event_id") or 0) > latest_cursor:
                newly_arrived.append({
                    "kind": "consultation_answer",
                    "module_instance_id": child_rep["module_instance_id"],
                    "question": child_rep.get("focus"),
                    "answer": child_rep.get("answer"),
                    "source_refs": child_rep.get("source_refs") or [],
                    "report_ref": child_rep.get("report_ref"),
                    "has_counterevidence": bool(child_rep.get("has_counterevidence")),
                })
        from . import module_guidance
        for gitem in module_guidance.history_for_module(conn, run_id, mid):
            if gitem.get("status") == "REPLIED" and gitem.get("reply"):
                newly_arrived.append({
                    "kind": "guidance_reply",
                    "guidance_id": gitem.get("guidance_id"),
                    "reply": gitem["reply"],
                })
    else:
        for ans in v62_reports.consultation_short_answers(
            conn, run_id, through_cursor=cursor_bound, after_event_id=latest_cursor
        ):
            newly_arrived.append({
                "kind": "consultation_answer",
                **ans,
            })
    ce_items = v62_reports.substantive_counterevidence(
        conn, run_id, scope=scope, goal_version=goal_version, through_cursor=cursor_bound
    )
    for ce in ce_items:
        if int(ce.get("latest_event_id") or 0) > latest_cursor:
            newly_arrived.append({
                "kind": "substantive_counterevidence",
                "summary": ce.get("summary"),
                "source_refs": ce.get("source_refs") or [],
                "origin_kind": ce.get("origin_kind"),
                "flag_ref": ce.get("flag_ref"),
                "report_ref": ce.get("report_ref"),
            })

    hint_refs: list[str] = []
    for item in newly_arrived:
        for rk in ("result_ref", "report_ref"):
            if isinstance(item.get(rk), str) and item[rk] not in hint_refs:
                hint_refs.append(item[rk])
        for sr in item.get("source_refs") or ():
            if isinstance(sr, str) and sr not in hint_refs:
                hint_refs.append(sr)
    authorized_read_hints: list[dict[str, Any]] = []
    if hint_refs:
        from .v6_goal import _is_json_artifact
        limited = hint_refs[:16]
        marks = ",".join("?" for _ in limited)
        by_ref = {
            r["artifact_ref"]: r
            for r in conn.execute(
                f"SELECT artifact_ref, media_type, rel_path FROM artifacts WHERE run_id=? AND artifact_ref IN ({marks})",
                (run_id, *limited),
            )
        }
        for href in limited:
            mrow = by_ref.get(href)
            if mrow is not None:
                authorized_read_hints.append({
                    "ref": href,
                    "media_type": mrow["media_type"],
                    "read_views": ["raw", "json_index", "json_pointer"] if _is_json_artifact(mrow) else ["raw"],
                })

    result = {
        "scope": scope,
        "prior_decisions": prior_decisions,
        "decision_rationale_and_evidence": latest_rationale,
        "open_questions_to_verify": open_questions,
        "newly_arrived_answers": newly_arrived,
        **({"authorized_read_hints": authorized_read_hints} if authorized_read_hints else {}),
    }
    return project_continuity_readability(
        conn,
        run_id,
        result,
        authorized_refs=authorized_refs,
        can_read_artifacts=can_read_artifacts,
    )


def record_thread_resumed(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    module_instance_id: str,
    task_id: str,
    attempt: int,
    continuation_mode: str,
    thread_id: str,
    original_thread_id: str | None = None,
    pool_id: str | None = None,
    fallback_reason: str | None = None,
) -> int | None:
    """Idempotently record how an OPEN module resumed (per target binding so fallback is never swallowed)."""
    payload: dict[str, Any] = {
        "module_instance_id": module_instance_id,
        "scope": f"module:{module_instance_id}",
        "task_id": task_id,
        "attempt": int(attempt),
        "continuation_mode": continuation_mode,
        "thread_id": thread_id,
    }
    if original_thread_id:
        payload["original_thread_id"] = original_thread_id
    if pool_id:
        payload["pool_id"] = pool_id
    if fallback_reason:
        payload["fallback_reason"] = fallback_reason
    with store.transaction(
        conn, transaction_owner="ModuleHierarchy", operation="record_thread_resumed", run_id=run_id
    ) as tx:
        existing = tx.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=? "
            "AND json_extract(payload_json,'$.task_id')=? AND json_extract(payload_json,'$.attempt')=? "
            "AND json_extract(payload_json,'$.thread_id')=? AND json_extract(payload_json,'$.continuation_mode')=? "
            "ORDER BY event_id DESC LIMIT 1",
            (run_id, EVENT_THREAD_RESUMED, module_instance_id, task_id, int(attempt), thread_id, continuation_mode),
        ).fetchone()
        if existing is not None:
            return int(existing["event_id"])
        return store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_THREAD_RESUMED,
            actor="gx:module",
            subject_kind="module",
            subject_id=module_instance_id,
            payload=payload,
            evidence_level="EXECUTION_OBSERVED",
        )


def record_child_wake(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    parent_module_instance_id: str,
    child_module_instance_id: str,
    child_status: str,
    report_ref: str | None,
    event_id: int,
    has_counterevidence: bool = False,
    counterevidence_escalated_to_run: bool = False,
) -> None:
    if not has_tables(conn):
        return
    now = clock.now_iso()
    conn.execute(
        """INSERT INTO p0_module_child_wakes(
               run_id, parent_module_instance_id, child_module_instance_id,
               child_status, report_ref, event_id, has_counterevidence,
               counterevidence_escalated_to_run, delivered_to_parent, created_at
           ) VALUES(?,?,?,?,?,?,?,?,0,?)
           ON CONFLICT(run_id, parent_module_instance_id, child_module_instance_id) DO UPDATE SET
               child_status=excluded.child_status,
               report_ref=COALESCE(excluded.report_ref, p0_module_child_wakes.report_ref),
               event_id=excluded.event_id,
               has_counterevidence=MAX(p0_module_child_wakes.has_counterevidence, excluded.has_counterevidence),
               counterevidence_escalated_to_run=MAX(
                   p0_module_child_wakes.counterevidence_escalated_to_run,
                   excluded.counterevidence_escalated_to_run
               )""",
        (
            run_id,
            parent_module_instance_id,
            child_module_instance_id,
            child_status,
            report_ref,
            int(event_id),
            1 if has_counterevidence else 0,
            1 if counterevidence_escalated_to_run else 0,
            now,
        ),
    )


def child_wakes_for_parent(
    conn: sqlite3.Connection,
    run_id: str,
    parent_module_instance_id: str,
    *,
    after_event_id: int | None = None,
) -> list[dict[str, Any]]:
    if not has_tables(conn):
        return []
    if after_event_id is None:
        rows = conn.execute(
            "SELECT * FROM p0_module_child_wakes WHERE run_id=? AND parent_module_instance_id=? ORDER BY event_id",
            (run_id, parent_module_instance_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM p0_module_child_wakes WHERE run_id=? AND parent_module_instance_id=? "
            "AND event_id>? ORDER BY event_id",
            (run_id, parent_module_instance_id, int(after_event_id)),
        ).fetchall()
    return [dict(r) for r in rows]


def has_unseen_child_wake(
    conn: sqlite3.Connection,
    run_id: str,
    parent_module_instance_id: str,
    *,
    after_event_id: int,
) -> bool:
    if not has_tables(conn):
        return False
    return bool(
        conn.execute(
            "SELECT 1 FROM p0_module_child_wakes WHERE run_id=? AND parent_module_instance_id=? "
            "AND event_id>? LIMIT 1",
            (run_id, parent_module_instance_id, int(after_event_id)),
        ).fetchone()
    )


def is_readonly_background_seat(module_row: Any) -> bool:
    if module_row is None:
        return False
    try:
        grant = json.loads(module_row["grant_json"] or "{}")
    except (ValueError, KeyError, TypeError):
        return False
    return bool(isinstance(grant, dict) and (grant.get("diagnostic_readonly") or grant.get("closeout_audit")))


def report_has_counterevidence(
    conn: sqlite3.Connection,
    run_id: str,
    report_ref: str | None,
) -> bool:
    """Return True iff the published module report bundle contains substantive counterevidence."""
    if not report_ref:
        return False
    if has_tables(conn):
        wrow = conn.execute(
            "SELECT has_counterevidence FROM p0_module_child_wakes WHERE run_id=? AND report_ref=? LIMIT 1",
            (run_id, report_ref),
        ).fetchone()
        if wrow is not None and int(wrow["has_counterevidence"] or 0) == 1:
            return True
    try:
        from ..artifacts import ArtifactService
        bundle = ArtifactService(conn).read_json(report_ref)
    except Exception:
        return False
    if not isinstance(bundle, dict):
        return False
    return any(
        isinstance(f, dict) and f.get("kind") == "counterevidence"
        for f in (bundle.get("findings") or ())
    )


def exempt_from_run_closeout(
    conn: sqlite3.Connection,
    run_id: str,
    module_row: Any,
    *,
    report_ref: str | None = None,
) -> bool:
    """Pure read-only diagnostic seats and ordinary L2 consultation workers do not block Run closeout,
    UNLESS a completed report contains substantive counterevidence affecting scientific conclusions."""
    if module_row is None:
        return False
    mid = module_row["module_instance_id"]
    is_exempt_role = is_readonly_background_seat(module_row) or is_ordinary_consultation(conn, mid)
    if not is_exempt_role:
        return False
    if report_ref is not None and report_has_counterevidence(conn, run_id, report_ref):
        return False
    return True


def child_report_summaries(
    conn: sqlite3.Connection,
    run_id: str,
    parent_module_instance_id: str,
) -> list[dict[str, Any]]:
    """Build concise, traceable short-answer summaries of completed child L2 workers for parent L1's brief."""
    from ..artifacts import ArtifactService
    from . import v62_reports

    wakes = child_wakes_for_parent(conn, run_id, parent_module_instance_id)
    if not wakes:
        return []
    assets = ArtifactService(conn)
    out: list[dict[str, Any]] = []
    for wake in wakes:
        cid = wake["child_module_instance_id"]
        mrow = conn.execute(
            "SELECT module_instance_id, focus, expected_delivery, status, grant_json "
            "FROM v62_modules WHERE run_id=? AND module_instance_id=?",
            (run_id, cid),
        ).fetchone()
        if mrow is None:
            continue
        entry: dict[str, Any] = {
            "module_instance_id": cid,
            "focus": mrow["focus"],
            "status": wake["child_status"] or mrow["status"],
            "event_id": wake["event_id"],
            "has_counterevidence": bool(wake["has_counterevidence"]),
        }
        rref = wake.get("report_ref")
        if rref:
            entry["report_ref"] = rref
            rrow = conn.execute(
                "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                (run_id, rref),
            ).fetchone()
            if rrow is not None:
                rec = json.loads(rrow["receipt_json"])
                entry["source_refs"] = list(rec.get("source_refs") or ())
            try:
                bundle = assets.read_json(rref)
                if isinstance(bundle, dict):
                    findings_list = [
                        {k: f[k] for k in ("text", "source_refs", "kind") if k in f}
                        for f in (bundle.get("findings") or ())
                        if isinstance(f, dict)
                    ]
                    entry["findings"] = findings_list
                    sa = bundle.get("short_answer") if isinstance(bundle.get("short_answer"), dict) else None
                    if sa and isinstance(sa.get("answer"), str) and sa["answer"].strip():
                        entry["answer"] = sa["answer"].strip()
                        if sa.get("source_refs"):
                            entry["source_refs"] = list(dict.fromkeys([*(entry.get("source_refs") or ()), *sa["source_refs"]]))
                    elif findings_list:
                        entry["answer"] = " ".join(
                            str(f["text"]).strip() for f in findings_list if isinstance(f.get("text"), str) and f["text"].strip()
                        )
                    entry["question"] = mrow["focus"]
                    if bundle.get("gaps"):
                        entry["gaps"] = list(bundle["gaps"])
                        if "gaps_attribution" in bundle:
                            entry["gaps_attribution"] = bundle["gaps_attribution"]
                    if bundle.get("next_steps"):
                        entry["next_steps"] = list(bundle["next_steps"])
                    if bundle.get("artifact_refs"):
                        entry["artifact_refs"] = list(bundle["artifact_refs"])
                    ce = v62_reports.project_counterevidence(bundle, report_ref=rref, include_metadata=True)
                    if ce:
                        entry["counterevidence"] = ce
                        entry["has_counterevidence"] = True
            except Exception:
                pass
        out.append(entry)
    return out


def delivered_child_refs(
    conn: sqlite3.Connection,
    run_id: str,
    parent_module_instance_id: str,
) -> list[str]:
    """Return report_refs and released source_refs from completed child L2 workers visible to parent L1."""
    refs: list[str] = []
    for wake in child_wakes_for_parent(conn, run_id, parent_module_instance_id):
        rref = wake.get("report_ref")
        if not rref:
            continue
        refs.append(rref)
        rrow = conn.execute(
            "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
            (run_id, rref),
        ).fetchone()
        if rrow is not None:
            rec = json.loads(rrow["receipt_json"])
            for sref in rec.get("source_refs") or ():
                if isinstance(sref, str) and sref:
                    refs.append(sref)
    return list(dict.fromkeys(refs))
