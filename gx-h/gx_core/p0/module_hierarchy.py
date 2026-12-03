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
EVENT_CHILD_REPORTED = "v62.module.child_reported"
EVENT_CHILD_ENDED = "v62.module.child_ended"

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


def last_resumable_thread(
    conn: sqlite3.Connection,
    run_id: str,
    module_instance_id: str,
    *,
    expected_pool_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the module's most recent live, non-terminal thread suitable for in-place thread/resume."""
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
    if conn.execute("SELECT 1 FROM p0_root_terminals WHERE thread_id=?", (tid,)).fetchone():
        return None
    # Never hijack a thread whose lease is still unreleased on a live claimed/running task.
    if rrow["lease_id"]:
        live_lease = conn.execute(
            "SELECT 1 FROM leases l JOIN tasks t ON t.task_id=l.task_id "
            "WHERE l.lease_id=? AND l.released_at IS NULL AND t.status IN ('CLAIMED','RUNNING')",
            (rrow["lease_id"],),
        ).fetchone()
        if live_lease is not None:
            return None
    return {
        "thread_id": tid,
        "pool_id": pool_id,
        "root_key": rrow["root_key"] or candidate_root_key,
    }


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
    """Idempotently record how an OPEN module resumed (same thread preferred, fallback preserved)."""
    existing = conn.execute(
        "SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=? "
        "AND json_extract(payload_json,'$.task_id')=? AND json_extract(payload_json,'$.attempt')=? "
        "ORDER BY event_id DESC LIMIT 1",
        (run_id, EVENT_THREAD_RESUMED, module_instance_id, task_id, int(attempt)),
    ).fetchone()
    if existing is not None:
        return int(existing["event_id"])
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


def is_readonly_diagnostic(module_row: Any) -> bool:
    if module_row is None:
        return False
    try:
        grant = json.loads(module_row["grant_json"] or "{}")
    except (ValueError, KeyError, TypeError):
        return False
    return bool(isinstance(grant, dict) and grant.get("diagnostic_readonly"))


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
    is_exempt_role = is_readonly_diagnostic(module_row) or is_ordinary_consultation(conn, mid)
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
                    entry["findings"] = [
                        {k: f[k] for k in ("text", "source_refs", "kind") if k in f}
                        for f in (bundle.get("findings") or ())
                        if isinstance(f, dict)
                    ]
                    if bundle.get("gaps"):
                        entry["gaps"] = list(bundle["gaps"])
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
