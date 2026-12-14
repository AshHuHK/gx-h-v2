"""Persistent dual-pool seat routing, 4-fact report handoff accounting, branch-adopted versions, and pinned handoff headers."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from ..artifacts.tabular import parsed_content_type
from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..hostobs import host_policy

HANDOFF_STATES = ("REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED")
_STATE_ORDER = {state: idx for idx, state in enumerate(HANDOFF_STATES)}
HANDOFF_FACT_KINDS = (
    "summary_delivered",
    "explicit_body_read",
    "decision_cited",
    "action_materialized",
)
RESEARCH_ROLES = ("target_spec", "evaluation_criteria", "research_conditions")
BRANCH_ADOPTED_ROLES = (*RESEARCH_ROLES, "candidate_cohort")
_NON_GOVERNING_ARTIFACT_KINDS = frozenset(
    {
        "module_report_bundle",
        "research_decision",
        "research_brief",
        "v6_decision",
        "input_manifest",
    }
)
_RUN_ORIGINAL_ORIGINS = frozenset({"RUN_INPUT", "USER_INPUT", "PI_ORIGINAL", "UPLOAD"})
CONSTRAINT_KEYS = (
    "target_spec_ref",
    "candidate_cohort_ref",
    "artifact_shas",
    "hotspot_residues",
    "forbidden_residues",
    "forbidden_clearance_angstrom",
    "residue_offset",
    "numbering",
    "signal_peptide_offset",
    "uniprot_to_auth_offset",
    "design_constraints",
    "closure_type",
)
HEADER_MAX_BYTES = 6144
CONSTRAINT_JSON_MAX_BYTES = 262144


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
    )


def roots_has_pool_columns(conn: sqlite3.Connection) -> bool:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(p0_roots)")}
    return "pool_id" in cols and "seat_category" in cols


def has_multi_pool_seats(conn: sqlite3.Connection, run_id: str) -> bool:
    pools_seen: set[str] = set()
    if _has_table(conn, "p0_scope_seats"):
        for (pid,) in conn.execute(
            "SELECT DISTINCT pool_id FROM p0_scope_seats WHERE run_id=? AND pool_id IS NOT NULL",
            (run_id,),
        ):
            pools_seen.add(pid)
    if len(pools_seen) > 1:
        return True
    if roots_has_pool_columns(conn):
        for (pid,) in conn.execute(
            "SELECT DISTINCT pool_id FROM p0_roots WHERE run_id=? AND pool_id IS NOT NULL",
            (run_id,),
        ):
            pools_seen.add(pid)
    return len(pools_seen) > 1


def _normalize_spec(spec: dict[str, Any]) -> dict[str, Any]:
    ma = spec.get("multi_agent")
    return {
        "pool_id": str(spec["pool_id"]),
        "model_provider": str(spec["model_provider"]),
        "model": str(spec["model"]),
        "reasoning_effort": str(spec["reasoning_effort"]),
        "seat_category": str(spec["seat_category"]),
        "role": str(spec["role"]),
        "multi_agent": None if ma is None else bool(ma),
    }


def _row_to_spec(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    ma = row["multi_agent"]
    return {
        "pool_id": row["pool_id"],
        "model_provider": row["model_provider"],
        "model": row["model"],
        "reasoning_effort": row["reasoning_effort"],
        "seat_category": row["seat_category"],
        "role": row["role"],
        "multi_agent": None if ma is None else bool(ma),
    }


def load_scope_seat(conn: sqlite3.Connection, run_id: str, scope: str) -> dict[str, Any] | None:
    if not _has_table(conn, "p0_scope_seats"):
        return None
    row = conn.execute(
        "SELECT * FROM p0_scope_seats WHERE run_id=? AND scope=?",
        (run_id, scope),
    ).fetchone()
    return _row_to_spec(row)


def persist_scope_seat(tx: sqlite3.Connection, run_id: str, scope: str, spec: dict[str, Any]) -> dict[str, Any]:
    norm = _normalize_spec(spec)
    if not _has_table(tx, "p0_scope_seats"):
        return norm
    ma = None if norm["multi_agent"] is None else int(norm["multi_agent"])
    tx.execute(
        "INSERT OR IGNORE INTO p0_scope_seats("
        "run_id,scope,pool_id,model_provider,model,reasoning_effort,seat_category,role,multi_agent,created_at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            scope,
            norm["pool_id"],
            norm["model_provider"],
            norm["model"],
            norm["reasoning_effort"],
            norm["seat_category"],
            norm["role"],
            ma,
            clock.now_iso(),
        ),
    )
    return load_scope_seat(tx, run_id, scope) or norm


def load_task_seat(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    if not _has_table(conn, "p0_task_seats"):
        return None
    row = conn.execute("SELECT * FROM p0_task_seats WHERE task_id=?", (task_id,)).fetchone()
    return _row_to_spec(row)


def persist_task_seat(
    tx: sqlite3.Connection,
    task_id: str,
    run_id: str,
    scope: str,
    spec: dict[str, Any],
) -> dict[str, Any]:
    norm = _normalize_spec(spec)
    if not _has_table(tx, "p0_task_seats"):
        return norm
    ma = None if norm["multi_agent"] is None else int(norm["multi_agent"])
    tx.execute(
        "INSERT OR IGNORE INTO p0_task_seats("
        "task_id,run_id,scope,pool_id,model_provider,model,reasoning_effort,seat_category,role,multi_agent,created_at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            run_id,
            scope,
            norm["pool_id"],
            norm["model_provider"],
            norm["model"],
            norm["reasoning_effort"],
            norm["seat_category"],
            norm["role"],
            ma,
            clock.now_iso(),
        ),
    )
    return load_task_seat(tx, task_id) or norm


def resolve_and_persist_scope_seat(
    tx: sqlite3.Connection,
    run_id: str,
    scope: str,
    *,
    role: str | None = None,
    module_id: str | None = None,
    capabilities=(),
    capability_cards=(),
    tools=(),
    requested_seat_category: str | None = None,
    capabilities_inherited: bool = False,
    focus: str | None = None,
    expected_delivery: str | None = None,
    deliverable_stage: str | None = None,
    route_intent: str | None = None,
) -> dict[str, Any]:
    existing = load_scope_seat(tx, run_id, scope)
    if existing is not None:
        return existing
    from . import pools

    run_row = tx.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    spec = pools.resolve_seat_spec(
        run_row,
        scope=scope,
        role=role,
        module_id=module_id,
        capabilities=capabilities,
        capability_cards=capability_cards,
        tools=tools,
        requested_seat_category=requested_seat_category,
        capabilities_inherited=capabilities_inherited,
        focus=focus,
        expected_delivery=expected_delivery,
        deliverable_stage=deliverable_stage,
        route_intent=route_intent,
    )
    return persist_scope_seat(tx, run_id, scope, spec)


def _fallback_seat_for_role(run_row, role: str) -> dict[str, Any]:
    from . import pools

    profile = host_policy.p0_role_for_run(run_row, role)
    provider = profile.get("provider") or host_policy.p0_provider_for_run(run_row)
    pool_id = pools.pool_for_provider(provider)
    if role == "main":
        seat_category = "main"
    elif role in ("planner", "coordinator", "decision", "lead"):
        seat_category = "run_lead"
    else:
        seat_category = role
    return _normalize_spec(
        {
            "pool_id": pool_id,
            "model_provider": provider,
            "model": profile["model"],
            "reasoning_effort": profile["effort"],
            "seat_category": seat_category,
            "role": role,
            "multi_agent": profile.get("multi_agent"),
        }
    )


def seat_for_task(conn: sqlite3.Connection, run_row, task_row) -> dict[str, Any]:
    """Resolve the authoritative seat for a task (or Main when task_row is None)."""
    if task_row is None:
        saved = load_scope_seat(conn, run_row["run_id"], "main")
        if saved is not None:
            return saved
        from . import pools
        return _normalize_spec(pools.resolve_seat_spec(run_row, scope="main", role="main"))

    task_id = task_row["task_id"]
    saved = load_task_seat(conn, task_id)
    if saved is not None:
        return saved

    raw_input = task_row["input_json"] if "input_json" in task_row.keys() else None
    if isinstance(raw_input, str) and raw_input:
        try:
            parsed = json.loads(raw_input)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("seat_spec"), dict):
            seat = parsed["seat_spec"]
            if all(seat.get(k) for k in ("pool_id", "model_provider", "model", "reasoning_effort", "seat_category", "role")):
                return _normalize_spec(seat)

    if _has_table(conn, "v6_decision_tasks") and _has_table(conn, "p0_scope_seats"):
        scope_row = conn.execute(
            "SELECT scope FROM v6_decision_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if scope_row is not None:
            scoped = load_scope_seat(conn, run_row["run_id"], scope_row["scope"])
            if scoped is not None:
                return scoped

    return _fallback_seat_for_role(run_row, task_row["role"])


def seats_by_pool(conn: sqlite3.Connection, run_id: str) -> dict[str, dict[str, Any]]:
    """Read-only summary of seats grouped by pool_id for status views."""
    from . import pools

    grouped: dict[str, dict[str, Any]] = {}

    def _add(pool_id: str, scope: str, provider: str | None, model: str | None, category: str | None) -> None:
        bucket = grouped.setdefault(
            pool_id,
            {
                "pool_id": pool_id,
                "scopes": [],
                "providers": set(),
                "models": set(),
                "seat_categories": set(),
            },
        )
        if scope and scope not in bucket["scopes"]:
            bucket["scopes"].append(scope)
        if provider:
            bucket["providers"].add(provider)
        if model:
            bucket["models"].add(model)
        if category:
            bucket["seat_categories"].add(category)

    if _has_table(conn, "p0_scope_seats"):
        rows = conn.execute(
            "SELECT scope,pool_id,model_provider,model,seat_category "
            "FROM p0_scope_seats WHERE run_id=? ORDER BY created_at, scope",
            (run_id,),
        ).fetchall()
        for row in rows:
            _add(row["pool_id"], row["scope"], row["model_provider"], row["model"], row["seat_category"])

    if not grouped and _has_table(conn, "p0_roots"):
        has_cols = roots_has_pool_columns(conn)
        sql = (
            "SELECT r.role,r.provider,r.model,"
            + ("r.pool_id,r.seat_category," if has_cols else "NULL AS pool_id,NULL AS seat_category,")
            + "d.scope FROM p0_roots r LEFT JOIN v6_decision_tasks d ON d.run_id=r.run_id AND d.task_id=r.task_id "
            "WHERE r.run_id=? ORDER BY r.rowid"
        )
        for row in conn.execute(sql, (run_id,)):
            pid = row["pool_id"] or (pools.pool_for_provider(row["provider"]) if row["provider"] else pools.OAUTH_POOL)
            scope = row["scope"] or ("main" if row["role"] == "main" else f"role:{row['role']}")
            _add(pid, scope, row["provider"], row["model"], row["seat_category"] or row["role"])

    out: dict[str, dict[str, Any]] = {}
    for pid in sorted(grouped):
        bucket = grouped[pid]
        out[pid] = {
            "pool_id": pid,
            "scopes": bucket["scopes"],
            "seat_count": len(bucket["scopes"]),
            "providers": sorted(bucket["providers"]),
            "models": sorted(bucket["models"]),
            "seat_categories": sorted(bucket["seat_categories"]),
        }
    return out


# ---------------------------------------------------------------------------
# 3-State Report Handoff: REPORT_DELIVERED -> LEAD_READ -> LEAD_ADOPTED
# ---------------------------------------------------------------------------

def _module_seat_meta(conn: sqlite3.Connection, run_id: str, scope: str) -> tuple[str | None, str | None, str | None, str | None]:
    seat = load_scope_seat(conn, run_id, scope)
    if seat is not None:
        return seat["pool_id"], seat["seat_category"], seat["model_provider"], seat["model"]
    if _has_table(conn, "p0_roots") and _has_table(conn, "v6_decision_tasks"):
        has_cols = roots_has_pool_columns(conn)
        cols = "r.pool_id,r.seat_category,r.provider,r.model" if has_cols else "NULL AS pool_id,NULL AS seat_category,r.provider,r.model"
        row = conn.execute(
            f"SELECT {cols} FROM p0_roots r JOIN v6_decision_tasks d USING(run_id,task_id) "
            "WHERE d.run_id=? AND d.scope=? ORDER BY r.rowid DESC LIMIT 1",
            (run_id, scope),
        ).fetchone()
        if row is not None:
            return row["pool_id"], row["seat_category"], row["provider"], row["model"]
    return None, None, None, None


def record_report_delivered(
    tx: sqlite3.Connection,
    run_id: str,
    module_row,
    report_ref: str,
    published_event_id: int,
    wake_event_id: int | None,
    author_kind: str,
    *,
    report_status: str | None = None,
) -> dict[str, Any] | None:
    if not _has_table(tx, "p0_report_handoffs"):
        return None
    mid = module_row["module_instance_id"]
    scope = module_row["scope"]
    if report_status is None:
        status_row = tx.execute(
            "SELECT status FROM v62_modules WHERE module_instance_id=?",
            (mid,),
        ).fetchone()
        report_status = status_row[0] if status_row else module_row["status"]
    pool_id, seat_category, provider, model = _module_seat_meta(tx, run_id, scope)
    now = clock.now_iso()
    tx.execute(
        "INSERT INTO p0_report_handoffs("
        "report_ref,run_id,module_instance_id,report_status,handoff_state,author_kind,"
        "pool_id,seat_category,provider,model,published_event_id,wake_event_id,delivered_at"
        ") VALUES(?,?,?,?,'REPORT_DELIVERED',?,?,?,?,?,?,?,?) "
        "ON CONFLICT(report_ref) DO UPDATE SET wake_event_id=coalesce(p0_report_handoffs.wake_event_id,excluded.wake_event_id)",
        (
            report_ref,
            run_id,
            mid,
            report_status,
            author_kind,
            pool_id,
            seat_category,
            provider,
            model,
            published_event_id,
            wake_event_id,
            now,
        ),
    )
    if _has_table(tx, "p0_report_handoff_transitions"):
        tx.execute(
            "INSERT OR IGNORE INTO p0_report_handoff_transitions("
            "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
            ") VALUES(?,?,?,'REPORT_DELIVERED',?,NULL,NULL,NULL,?)",
            (run_id, report_ref, mid, str(published_event_id), now),
        )
    row = tx.execute("SELECT * FROM p0_report_handoffs WHERE report_ref=?", (report_ref,)).fetchone()
    return dict(row) if row else None


def update_wake_event(
    tx: sqlite3.Connection,
    run_id: str,
    report_refs,
    wake_event_id: int | None,
) -> None:
    if wake_event_id is None or not report_refs or not _has_table(tx, "p0_report_handoffs"):
        return
    refs = [r for r in dict.fromkeys(report_refs) if isinstance(r, str) and r]
    for ref in refs:
        tx.execute(
            "UPDATE p0_report_handoffs SET wake_event_id=? "
            "WHERE run_id=? AND report_ref=? AND wake_event_id IS NULL",
            (wake_event_id, run_id, ref),
        )


def _report_module_map(conn: sqlite3.Connection, run_id: str, report_refs: Iterable[str]) -> dict[str, str]:
    """Return {report_ref: module_instance_id} for known module reports in this run."""
    refs = [r for r in dict.fromkeys(report_refs) if isinstance(r, str) and r]
    if not refs:
        return {}
    found: dict[str, str] = {}
    placeholders = ",".join("?" for _ in refs)
    if _has_table(conn, "p0_report_handoffs"):
        for row in conn.execute(
            f"SELECT report_ref,module_instance_id FROM p0_report_handoffs "
            f"WHERE run_id=? AND report_ref IN ({placeholders})",
            (run_id, *refs),
        ):
            found[row["report_ref"]] = row["module_instance_id"]
    missing = [r for r in refs if r not in found]
    if missing and _has_table(conn, "v62_module_reports"):
        m_placeholders = ",".join("?" for _ in missing)
        for row in conn.execute(
            f"SELECT report_ref,module_instance_id FROM v62_module_reports "
            f"WHERE run_id=? AND report_ref IN ({m_placeholders})",
            (run_id, *missing),
        ):
            found[row["report_ref"]] = row["module_instance_id"]
    return found


def _artifact_sha(conn: sqlite3.Connection, run_id: str, artifact_ref: str | None) -> str | None:
    if not artifact_ref:
        return None
    row = conn.execute(
        "SELECT sha256 FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
        (artifact_ref, run_id),
    ).fetchone()
    return row["sha256"] if row else None


def _resolve_pool_id(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    pool_id: str | None = None,
    thread_id: str | None = None,
    task_id: str | None = None,
    scope: str | None = None,
) -> str | None:
    if pool_id:
        return str(pool_id)
    if thread_id and _has_table(conn, "p0_roots") and roots_has_pool_columns(conn):
        row = conn.execute(
            "SELECT pool_id FROM p0_roots WHERE run_id=? AND thread_id=? ORDER BY rowid DESC LIMIT 1",
            (run_id, thread_id),
        ).fetchone()
        if row and row["pool_id"]:
            return row["pool_id"]
    if task_id:
        tseat = load_task_seat(conn, task_id)
        if tseat and tseat.get("pool_id"):
            return tseat["pool_id"]
    if scope:
        sseat = load_scope_seat(conn, run_id, scope)
        if sseat and sseat.get("pool_id"):
            return sseat["pool_id"]
    return None


def _insert_handoff_fact(
    tx: sqlite3.Connection,
    *,
    run_id: str,
    report_ref: str,
    module_instance_id: str,
    fact_kind: str,
    fact_key: str,
    actor_kind: str,
    actor_id: str | None = None,
    pool_id: str | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    task_id: str | None = None,
    call_id: str | None = None,
    decision_ref: str | None = None,
    artifact_ref: str | None = None,
    artifact_sha256: str | None = None,
    read_scope: str | None = None,
    page_range: Mapping[str, Any] | None = None,
    action_kind: str | None = None,
    action_ref: str | None = None,
    detail: Mapping[str, Any] | None = None,
    at: str | None = None,
) -> bool:
    if not _has_table(tx, "p0_report_handoff_facts"):
        return False
    page_json = ids.canonical_json(dict(page_range)) if page_range is not None else None
    detail_json = ids.canonical_json(dict(detail)) if detail is not None else None
    cur = tx.execute(
        "INSERT OR IGNORE INTO p0_report_handoff_facts("
        "run_id,report_ref,module_instance_id,fact_kind,fact_key,"
        "actor_kind,actor_id,pool_id,thread_id,turn_id,task_id,call_id,"
        "decision_ref,artifact_ref,artifact_sha256,read_scope,page_range_json,"
        "action_kind,action_ref,detail_json,at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            report_ref,
            module_instance_id,
            fact_kind,
            fact_key,
            actor_kind,
            actor_id,
            pool_id,
            thread_id,
            turn_id,
            task_id,
            call_id,
            decision_ref,
            artifact_ref,
            artifact_sha256,
            read_scope,
            page_json,
            action_kind,
            action_ref,
            detail_json,
            at or clock.now_iso(),
        ),
    )
    return bool(cur.rowcount)


def _source_alias_maps(conn: sqlite3.Connection, run_id: str) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Map source_id -> artifact_ref and artifact_ref -> set[source_id] within a run."""
    src_to_art: dict[str, str] = {}
    art_to_srcs: dict[str, set[str]] = {}

    def _link(src_id: str | None, art_ref: str | None) -> None:
        if isinstance(src_id, str) and src_id and isinstance(art_ref, str) and art_ref:
            src_to_art.setdefault(src_id, art_ref)
            art_to_srcs.setdefault(art_ref, set()).add(src_id)

    if _has_table(conn, "events"):
        for row in conn.execute(
            "SELECT subject_id, json_extract(payload_json,'$.artifact_ref') AS art_ref "
            "FROM events WHERE run_id=? AND kind='v6.observation.added' AND subject_kind='source'",
            (run_id,),
        ):
            _link(row["subject_id"], row["art_ref"])
    if _has_table(conn, "sources"):
        for row in conn.execute(
            "SELECT s.source_id, s.blob_artifact_ref FROM sources s "
            "JOIN artifacts a ON a.artifact_ref=s.blob_artifact_ref "
            "WHERE a.run_id=? AND s.blob_artifact_ref IS NOT NULL",
            (run_id,),
        ):
            _link(row["source_id"], row["blob_artifact_ref"])
    return src_to_art, art_to_srcs


def _run_original_refs(
    conn: sqlite3.Connection,
    run_id: str,
    src_to_art: Mapping[str, str],
    art_to_srcs: Mapping[str, set[str]],
) -> set[str]:
    """Identify pre-existing run-level original inputs that no module produced."""
    originals: set[str] = set()

    def _add(ref: str | None) -> None:
        if not isinstance(ref, str) or not ref:
            return
        originals.add(ref)
        if ref in src_to_art:
            originals.add(src_to_art[ref])
        originals.update(art_to_srcs.get(ref, ()))

    run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run_row and run_row["inputs_json"]:
        try:
            inputs_doc = json.loads(run_row["inputs_json"])
        except ValueError:
            inputs_doc = {}
        if isinstance(inputs_doc, dict):
            for f in inputs_doc.get("files") or ():
                if isinstance(f, dict):
                    _add(f.get("artifact_ref"))
                    _add(f.get("source_id"))
                elif isinstance(f, str):
                    _add(f)

    if _has_table(conn, "v6_goals"):
        goal_row = conn.execute("SELECT materials_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        if goal_row and goal_row["materials_json"]:
            try:
                mats = json.loads(goal_row["materials_json"])
            except ValueError:
                mats = []
            if isinstance(mats, list):
                for item in mats:
                    if isinstance(item, dict):
                        _add(item.get("artifact_ref"))
                        _add(item.get("source_id"))
                    elif isinstance(item, str):
                        _add(item)

    if _has_table(conn, "artifacts"):
        placeholders = ",".join("?" for _ in _RUN_ORIGINAL_ORIGINS)
        for (ref,) in conn.execute(
            f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND origin IN ({placeholders})",
            (run_id, *sorted(_RUN_ORIGINAL_ORIGINS)),
        ):
            _add(ref)

    return originals


def _collect_run_reports(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    """Collect all module reports known for this run from handoffs and report receipts."""
    reports: dict[str, dict[str, Any]] = {}
    has_modules = _has_table(conn, "v62_modules")
    has_reports = _has_table(conn, "v62_module_reports")

    if _has_table(conn, "p0_report_handoffs"):
        sql = (
            "SELECT h.report_ref, h.module_instance_id, "
            + ("m.branch_id, " if has_modules else "NULL AS branch_id, ")
            + ("r.receipt_json " if has_reports else "NULL AS receipt_json ")
            + "FROM p0_report_handoffs h "
            + ("LEFT JOIN v62_modules m ON m.module_instance_id=h.module_instance_id " if has_modules else "")
            + (
                "LEFT JOIN v62_module_reports r ON r.run_id=h.run_id AND r.report_ref=h.report_ref "
                if has_reports
                else ""
            )
            + "WHERE h.run_id=? ORDER BY h.published_event_id, h.rowid"
        )
        for row in conn.execute(sql, (run_id,)):
            reports[row["report_ref"]] = {
                "report_ref": row["report_ref"],
                "module_instance_id": row["module_instance_id"],
                "branch_id": row["branch_id"],
                "receipt_json": row["receipt_json"],
                "in_handoffs": True,
            }

    if has_reports:
        sql = (
            "SELECT r.report_ref, r.module_instance_id, r.receipt_json, "
            + ("m.branch_id " if has_modules else "NULL AS branch_id ")
            + "FROM v62_module_reports r "
            + ("LEFT JOIN v62_modules m ON m.module_instance_id=r.module_instance_id " if has_modules else "")
            + "WHERE r.run_id=? ORDER BY r.rowid"
        )
        for row in conn.execute(sql, (run_id,)):
            if row["report_ref"] not in reports:
                reports[row["report_ref"]] = {
                    "report_ref": row["report_ref"],
                    "module_instance_id": row["module_instance_id"],
                    "branch_id": row["branch_id"],
                    "receipt_json": row["receipt_json"],
                    "in_handoffs": False,
                }
            elif not reports[row["report_ref"]]["receipt_json"] and row["receipt_json"]:
                reports[row["report_ref"]]["receipt_json"] = row["receipt_json"]

    return list(reports.values())


def match_reports_for_citations(
    conn: sqlite3.Connection,
    run_id: str,
    cited_refs: Iterable[str],
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Resolve which module reports are legitimately matched by `cited_refs`.

    A report R is matched ONLY if:
      1. R's own `report_ref` is directly in `cited_refs`, OR
      2. An artifact/source ref in `cited_refs` is exclusively traceable to R
         (exclusively produced by R's module's own jobs, or appearing in ONLY R's
         source/artifact refs and NOT a shared source across reports or run original).

    Shared source IDs across reports A and B NEVER trigger collateral matching of
    un-cited sibling reports.
    """
    cited = {r for r in (cited_refs or ()) if isinstance(r, str) and r}
    if not cited:
        return {}, set()
    report_rows = _collect_run_reports(conn, run_id)
    if not report_rows:
        return {}, set()

    src_to_art, art_to_srcs = _source_alias_maps(conn, run_id)
    run_originals = _run_original_refs(conn, run_id, src_to_art, art_to_srcs)
    all_report_refs = {r["report_ref"] for r in report_rows}
    has_nodes = _has_table(conn, "v6_nodes")
    has_artifacts = _has_table(conn, "artifacts")
    assets = ArtifactService(conn)

    def _expand_equiv(ref: str) -> set[str]:
        eq = {ref}
        if ref in src_to_art:
            art = src_to_art[ref]
            eq.add(art)
            eq.update(art_to_srcs.get(art, ()))
        if ref in art_to_srcs:
            eq.update(art_to_srcs[ref])
        return eq

    produced_owners: dict[str, set[str]] = {}
    ref_owners: dict[str, set[str]] = {}

    for rinfo in report_rows:
        r_ref = rinfo["report_ref"]
        branch_id = rinfo["branch_id"]
        produced: set[str] = set()
        referenced: set[str] = set()

        receipt: dict[str, Any] = {}
        if rinfo["receipt_json"]:
            try:
                parsed = json.loads(rinfo["receipt_json"])
                if isinstance(parsed, dict):
                    receipt = parsed
            except ValueError:
                receipt = {}

        for key in ("produced_artifact_refs", "exclusive_artifact_refs"):
            for item in receipt.get(key) or ():
                if isinstance(item, str) and item and item != r_ref:
                    produced.add(item)
        for item in receipt.get("source_refs") or ():
            if isinstance(item, str) and item and item != r_ref:
                referenced.add(item)

        if branch_id and has_nodes:
            for nrow in conn.execute(
                "SELECT result_ref,job_id FROM v6_nodes "
                "WHERE run_id=? AND branch_id=? AND status IN ('SUCCEEDED','REUSED')",
                (run_id, branch_id),
            ):
                if nrow["result_ref"] and nrow["result_ref"] != r_ref:
                    produced.add(nrow["result_ref"])
                if nrow["job_id"] and has_artifacts:
                    for (art_ref,) in conn.execute(
                        "SELECT artifact_ref FROM artifacts "
                        "WHERE run_id=? AND job_id=? AND origin='JOB_OUTPUT'",
                        (run_id, nrow["job_id"]),
                    ):
                        if art_ref and art_ref != r_ref:
                            produced.add(art_ref)

        # Inspect report bundle JSON on disk when available to distinguish job-produced
        # artifacts from read-only shared inputs.
        try:
            bundle = assets.read_json(r_ref)
        except Exception:
            bundle = None
        if isinstance(bundle, dict):
            for src in bundle.get("sources") or ():
                if not isinstance(src, dict):
                    continue
                s_ref = src.get("artifact_ref")
                if not isinstance(s_ref, str) or not s_ref or s_ref == r_ref:
                    continue
                referenced.add(s_ref)
                if any(isinstance(p, dict) and p.get("job_id") for p in (src.get("receipts") or ())):
                    produced.add(s_ref)
            for item in bundle.get("artifact_refs") or ():
                if isinstance(item, str) and item and item != r_ref:
                    referenced.add(item)
            for finding in bundle.get("findings") or ():
                if isinstance(finding, dict):
                    for item in finding.get("source_refs") or ():
                        if isinstance(item, str) and item and item != r_ref:
                            referenced.add(item)

        referenced.update(produced)
        for item in produced:
            for eq in _expand_equiv(item):
                produced_owners.setdefault(eq, set()).add(r_ref)
        for item in referenced:
            for eq in _expand_equiv(item):
                ref_owners.setdefault(eq, set()).add(r_ref)

    matches: dict[str, dict[str, Any]] = {}
    shared_cited: set[str] = set()

    # Classify each non-report citation once.
    exclusive_owner_of: dict[str, str] = {}
    for c in cited:
        if c in all_report_refs:
            continue
        equiv = _expand_equiv(c)
        p_owners: set[str] = set()
        r_owners: set[str] = set()
        for eq in equiv:
            p_owners.update(produced_owners.get(eq, ()))
            r_owners.update(ref_owners.get(eq, ()))
        if len(p_owners) == 1:
            exclusive_owner_of[c] = next(iter(p_owners))
        elif len(p_owners) == 0:
            if len(r_owners) == 1 and not (equiv & run_originals):
                exclusive_owner_of[c] = next(iter(r_owners))
            elif len(r_owners) > 1 or (equiv & run_originals):
                shared_cited.add(c)
        else:
            shared_cited.add(c)

    for rinfo in report_rows:
        r_ref = rinfo["report_ref"]
        direct = r_ref in cited
        exclusive_refs = sorted(c for c, owner in exclusive_owner_of.items() if owner == r_ref)
        if not direct and not exclusive_refs:
            continue
        matches[r_ref] = {
            "report_ref": r_ref,
            "module_instance_id": rinfo["module_instance_id"],
            "in_handoffs": rinfo["in_handoffs"],
            "direct": direct,
            "exclusive_refs": exclusive_refs,
            "matched_ref": r_ref if direct else exclusive_refs[0],
            "match_mode": "direct_report_ref" if direct else "exclusive_artifact_ref",
        }

    return matches, shared_cited


def record_summary_delivered(
    tx: sqlite3.Connection,
    run_id: str,
    report_refs,
    *,
    task_id: str | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    event_ref: str | int | None = None,
    seat_pool: str | None = None,
    brief_sha256: str | None = None,
    actor_kind: str = "lead",
    actor_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> list[str]:
    """Record summary_delivered facts when Lead receives a brief containing module summaries.

    Strictly orthogonal: NEVER records explicit_body_read and NEVER transitions
    p0_report_handoffs to LEAD_READ.
    """
    if not report_refs:
        return []
    rep_map = _report_module_map(tx, run_id, report_refs)
    if not rep_map:
        return []
    now = clock.now_iso()
    event_text = None if event_ref is None else str(event_ref)
    resolved_actor_id = actor_id or thread_id or task_id
    pool_id = _resolve_pool_id(
        tx,
        run_id,
        pool_id=seat_pool,
        thread_id=thread_id,
        task_id=task_id,
        scope="run" if actor_kind == "lead" else None,
    )
    recorded: list[str] = []
    for ref, mid in rep_map.items():
        # Deduplicate duplicate deliveries / re-deliveries of the same brief/turn.
        if turn_id or brief_sha256:
            key_material = [
                "summary_delivered",
                actor_kind,
                resolved_actor_id or "",
                turn_id or "",
                brief_sha256 or "",
            ]
        else:
            key_material = [
                "summary_delivered",
                actor_kind,
                resolved_actor_id or "",
                task_id or "",
                event_text or "",
            ]
        fact_key = "sd:" + ids.sha256_of_obj(key_material)[:32]
        fact_detail: dict[str, Any] = {}
        if event_text is not None:
            fact_detail["event_ref"] = event_text
        if brief_sha256 is not None:
            fact_detail["brief_sha256"] = brief_sha256
        if detail:
            fact_detail.update(detail)
        _insert_handoff_fact(
            tx,
            run_id=run_id,
            report_ref=ref,
            module_instance_id=mid,
            fact_kind="summary_delivered",
            fact_key=fact_key,
            actor_kind=actor_kind,
            actor_id=resolved_actor_id,
            pool_id=pool_id,
            thread_id=thread_id,
            turn_id=turn_id,
            task_id=task_id,
            artifact_ref=ref,
            artifact_sha256=_artifact_sha(tx, run_id, ref),
            read_scope="summary",
            detail=fact_detail or None,
            at=now,
        )
        recorded.append(ref)
    return recorded


def record_explicit_body_read(
    tx: sqlite3.Connection,
    run_id: str,
    report_ref: str,
    *,
    actor_kind: str,
    actor_id: str | None,
    pool_id: str | None = None,
    task_id: str | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    call_id: str | None = None,
    artifact_sha256: str | None = None,
    read_scope: str = "full",
    page_range: Mapping[str, Any] | None = None,
    event_ref: str | int | None = None,
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Record an explicit_body_read fact on an actual tool read (gx_read_artifact / endpoint page).

    Strict actor attribution: native_subagent/module/system reads are NEVER credited
    to Lead and NEVER transition p0_report_handoffs to LEAD_READ.
    """
    if not isinstance(report_ref, str) or not report_ref:
        return False
    rep_map = _report_module_map(tx, run_id, [report_ref])
    if report_ref not in rep_map:
        return False
    mid = rep_map[report_ref]
    now = clock.now_iso()
    event_text = None if event_ref is None else str(event_ref)
    resolved_actor_id = actor_id or thread_id or task_id
    resolved_pool = _resolve_pool_id(
        tx,
        run_id,
        pool_id=pool_id,
        thread_id=thread_id,
        task_id=task_id,
        scope="run" if actor_kind == "lead" else None,
    )
    sha = artifact_sha256 or _artifact_sha(tx, run_id, report_ref)
    page_dict = dict(page_range) if page_range is not None else None
    key_material = [
        "explicit_body_read",
        actor_kind,
        resolved_actor_id or "",
        thread_id or "",
        turn_id or "",
        call_id or "",
        event_text or "",
        read_scope or "",
        page_dict,
    ]
    fact_key = "ebr:" + ids.sha256_of_obj(key_material)[:32]
    fact_detail: dict[str, Any] = {}
    if event_text is not None:
        fact_detail["event_ref"] = event_text
    if detail:
        fact_detail.update(detail)
    _insert_handoff_fact(
        tx,
        run_id=run_id,
        report_ref=report_ref,
        module_instance_id=mid,
        fact_kind="explicit_body_read",
        fact_key=fact_key,
        actor_kind=actor_kind,
        actor_id=resolved_actor_id,
        pool_id=resolved_pool,
        thread_id=thread_id,
        turn_id=turn_id,
        task_id=task_id,
        call_id=call_id,
        artifact_ref=report_ref,
        artifact_sha256=sha,
        read_scope=read_scope,
        page_range=page_dict,
        detail=fact_detail or None,
        at=now,
    )
    # Only a real Lead read advances legacy p0_report_handoffs to LEAD_READ.
    if actor_kind == "lead" and _has_table(tx, "p0_report_handoffs"):
        tx.execute(
            "UPDATE p0_report_handoffs SET "
            "handoff_state=CASE WHEN handoff_state='REPORT_DELIVERED' THEN 'LEAD_READ' ELSE handoff_state END,"
            "read_task_id=coalesce(read_task_id,?),"
            "read_thread_id=coalesce(read_thread_id,?),"
            "read_turn_id=coalesce(read_turn_id,?),"
            "read_event_id=coalesce(read_event_id,?),"
            "read_at=coalesce(read_at,?) "
            "WHERE run_id=? AND report_ref=?",
            (task_id, thread_id, turn_id, event_text, now, run_id, report_ref),
        )
        if _has_table(tx, "p0_report_handoff_transitions"):
            tx.execute(
                "INSERT OR IGNORE INTO p0_report_handoff_transitions("
                "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
                ") VALUES(?,?,?,'LEAD_READ',?,?,?,NULL,?)",
                (run_id, report_ref, mid, event_text, thread_id, turn_id, now),
            )
    return True


def record_lead_read(
    tx: sqlite3.Connection,
    run_id: str,
    report_refs,
    *,
    task_id: str | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    event_ref: str | int | None = None,
    call_id: str | None = None,
    pool_id: str | None = None,
    read_scope: str = "full",
    page_range: Mapping[str, Any] | None = None,
) -> list[str]:
    """Backward-compatible helper recording explicit Lead body reads for `report_refs`."""
    if not report_refs:
        return []
    refs = [r for r in dict.fromkeys(report_refs) if isinstance(r, str) and r]
    updated: list[str] = []
    for ref in refs:
        if record_explicit_body_read(
            tx,
            run_id,
            ref,
            actor_kind="lead",
            actor_id=thread_id or task_id,
            pool_id=pool_id,
            task_id=task_id,
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call_id,
            read_scope=read_scope,
            page_range=page_range,
            event_ref=event_ref,
        ):
            updated.append(ref)
    return updated


def record_decision_cited(
    tx: sqlite3.Connection,
    run_id: str,
    cited_refs,
    *,
    decision_ref: str,
    event_id: int,
    thread_id: str | None = None,
    turn_id: str | None = None,
    task_id: str | None = None,
    call_id: str | None = None,
    actor_kind: str = "lead",
    actor_id: str | None = None,
    pool_id: str | None = None,
) -> list[str]:
    """Record decision_cited facts strictly for directly cited or exclusively-traceable reports.

    NEVER marks sibling reports sharing a source_id, and NEVER backfills LEAD_READ or
    explicit_body_read when Lead acted from a summary alone.
    """
    if not cited_refs:
        return []
    matches, shared_cited = match_reports_for_citations(tx, run_id, cited_refs)
    if not matches:
        return []
    now = clock.now_iso()
    event_text = str(event_id)
    resolved_actor_id = actor_id or thread_id or task_id
    resolved_pool = _resolve_pool_id(
        tx,
        run_id,
        pool_id=pool_id,
        thread_id=thread_id,
        task_id=task_id,
        scope="run" if actor_kind == "lead" else None,
    )
    has_handoffs = _has_table(tx, "p0_report_handoffs")
    has_transitions = _has_table(tx, "p0_report_handoff_transitions")
    adopted: list[str] = []
    for ref, info in matches.items():
        mid = info["module_instance_id"]
        matched_ref = info["matched_ref"]
        fact_key = "dc:" + ids.sha256_of_obj([decision_ref, int(event_id)])[:32]
        detail_doc: dict[str, Any] = {
            "event_id": int(event_id),
            "match_mode": info["match_mode"],
            "direct_report_ref": info["direct"],
            "exclusive_artifact_refs": info["exclusive_refs"],
        }
        if shared_cited:
            detail_doc["shared_source_refs_not_attributed"] = sorted(shared_cited)
        _insert_handoff_fact(
            tx,
            run_id=run_id,
            report_ref=ref,
            module_instance_id=mid,
            fact_kind="decision_cited",
            fact_key=fact_key,
            actor_kind=actor_kind,
            actor_id=resolved_actor_id,
            pool_id=resolved_pool,
            thread_id=thread_id,
            turn_id=turn_id,
            task_id=task_id,
            call_id=call_id,
            decision_ref=decision_ref,
            artifact_ref=matched_ref,
            artifact_sha256=_artifact_sha(tx, run_id, matched_ref),
            read_scope=None,
            detail=detail_doc,
            at=now,
        )
        if has_handoffs and info["in_handoffs"]:
            # Update adoption fields ONLY — never backfill read_at or LEAD_READ!
            tx.execute(
                "UPDATE p0_report_handoffs SET "
                "handoff_state='LEAD_ADOPTED',"
                "adopted_decision_ref=coalesce(adopted_decision_ref,?),"
                "adopted_event_id=coalesce(adopted_event_id,?),"
                "adopted_at=coalesce(adopted_at,?) "
                "WHERE run_id=? AND report_ref=?",
                (decision_ref, event_id, now, run_id, ref),
            )
            if has_transitions:
                tx.execute(
                    "INSERT OR IGNORE INTO p0_report_handoff_transitions("
                    "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
                    ") VALUES(?,?,?,'LEAD_ADOPTED',?,?,?,?,?)",
                    (run_id, ref, mid, event_text, thread_id, turn_id, decision_ref, now),
                )
        adopted.append(ref)
    return adopted


def record_lead_adopted(
    tx: sqlite3.Connection,
    run_id: str,
    cited_refs,
    *,
    decision_ref: str,
    event_id: int,
    thread_id: str | None = None,
    turn_id: str | None = None,
    task_id: str | None = None,
    call_id: str | None = None,
) -> list[str]:
    """Backward-compatible entry point delegating to strict `record_decision_cited`."""
    return record_decision_cited(
        tx,
        run_id,
        cited_refs,
        decision_ref=decision_ref,
        event_id=event_id,
        thread_id=thread_id,
        turn_id=turn_id,
        task_id=task_id,
        call_id=call_id,
    )


def record_action_materialized(
    tx: sqlite3.Connection,
    run_id: str,
    report_refs,
    *,
    decision_ref: str | None,
    action_kind: str,
    action_ref: str,
    event_ref: str | int | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    task_id: str | None = None,
    call_id: str | None = None,
    actor_kind: str = "lead",
    actor_id: str | None = None,
    pool_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> list[str]:
    """Record concrete downstream effects linked to governing decision versions.

    Supports multiple distinct materialized actions per report; deduplicates replays
    of the same (decision_ref, action_kind, action_ref).
    """
    if not report_refs or not action_kind or not action_ref:
        return []
    rep_map = _report_module_map(tx, run_id, report_refs)
    if not rep_map:
        return []
    now = clock.now_iso()
    event_text = None if event_ref is None else str(event_ref)
    resolved_actor_id = actor_id or thread_id or task_id
    resolved_pool = _resolve_pool_id(
        tx,
        run_id,
        pool_id=pool_id,
        thread_id=thread_id,
        task_id=task_id,
        scope="run" if actor_kind == "lead" else None,
    )
    fact_key = "am:" + ids.sha256_of_obj([decision_ref or "", action_kind, action_ref])[:32]
    fact_detail: dict[str, Any] = {}
    if event_text is not None:
        fact_detail["event_ref"] = event_text
    if detail:
        fact_detail.update(detail)
    recorded: list[str] = []
    for ref, mid in rep_map.items():
        _insert_handoff_fact(
            tx,
            run_id=run_id,
            report_ref=ref,
            module_instance_id=mid,
            fact_kind="action_materialized",
            fact_key=fact_key,
            actor_kind=actor_kind,
            actor_id=resolved_actor_id,
            pool_id=resolved_pool,
            thread_id=thread_id,
            turn_id=turn_id,
            task_id=task_id,
            call_id=call_id,
            decision_ref=decision_ref,
            artifact_ref=ref,
            artifact_sha256=_artifact_sha(tx, run_id, ref),
            read_scope=None,
            action_kind=action_kind,
            action_ref=action_ref,
            detail=fact_detail or None,
            at=now,
        )
        recorded.append(ref)
    return recorded


def _empty_facts_bundle() -> dict[str, Any]:
    return {
        "summary_delivered": [],
        "explicit_body_read": [],
        "decision_cited": [],
        "action_materialized": [],
        "fact_flags": {
            "summary_delivered": False,
            "explicit_body_read": False,
            "lead_explicit_body_read": False,
            "subagent_explicit_body_read": False,
            "decision_cited": False,
            "action_materialized": False,
        },
    }


def _facts_by_report(conn: sqlite3.Connection, run_id: str) -> dict[str, dict[str, Any]]:
    if not _has_table(conn, "p0_report_handoff_facts"):
        return {}
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in conn.execute(
        "SELECT * FROM p0_report_handoff_facts WHERE run_id=? ORDER BY fact_id",
        (run_id,),
    ):
        page_range = None
        if row["page_range_json"]:
            try:
                page_range = json.loads(row["page_range_json"])
            except ValueError:
                page_range = None
        detail = None
        if row["detail_json"]:
            try:
                detail = json.loads(row["detail_json"])
            except ValueError:
                detail = None
        entry = {
            "fact_id": row["fact_id"],
            "fact_kind": row["fact_kind"],
            "fact_key": row["fact_key"],
            "actor_kind": row["actor_kind"],
            "actor_id": row["actor_id"],
            "pool_id": row["pool_id"],
            "thread_id": row["thread_id"],
            "turn_id": row["turn_id"],
            "task_id": row["task_id"],
            "call_id": row["call_id"],
            "decision_ref": row["decision_ref"],
            "artifact_ref": row["artifact_ref"],
            "artifact_sha256": row["artifact_sha256"],
            "read_scope": row["read_scope"],
            "page_range": page_range,
            "action_kind": row["action_kind"],
            "action_ref": row["action_ref"],
            "detail": detail,
            "at": row["at"],
        }
        bucket = grouped.setdefault(row["report_ref"], {k: [] for k in HANDOFF_FACT_KINDS})
        if row["fact_kind"] in bucket:
            bucket[row["fact_kind"]].append(entry)

    out: dict[str, dict[str, Any]] = {}
    for report_ref, bucket in grouped.items():
        reads = bucket["explicit_body_read"]
        out[report_ref] = {
            "summary_delivered": bucket["summary_delivered"],
            "explicit_body_read": reads,
            "decision_cited": bucket["decision_cited"],
            "action_materialized": bucket["action_materialized"],
            "fact_flags": {
                "summary_delivered": bool(bucket["summary_delivered"]),
                "explicit_body_read": bool(reads),
                "lead_explicit_body_read": any(r.get("actor_kind") == "lead" for r in reads),
                "subagent_explicit_body_read": any(r.get("actor_kind") == "native_subagent" for r in reads),
                "decision_cited": bool(bucket["decision_cited"]),
                "action_materialized": bool(bucket["action_materialized"]),
            },
        }
    return out


def report_handoffs(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    if not _has_table(conn, "p0_report_handoffs"):
        return []
    rows = conn.execute(
        "SELECT h.*, m.module_id, m.scope, m.round "
        "FROM p0_report_handoffs h "
        "LEFT JOIN v62_modules m ON m.module_instance_id=h.module_instance_id "
        "WHERE h.run_id=? ORDER BY h.published_event_id, h.rowid",
        (run_id,),
    ).fetchall()
    transitions_by_ref: dict[str, list[dict[str, Any]]] = {}
    if _has_table(conn, "p0_report_handoff_transitions"):
        for t in conn.execute(
            "SELECT * FROM p0_report_handoff_transitions WHERE run_id=? ORDER BY at, rowid",
            (run_id,),
        ):
            transitions_by_ref.setdefault(t["report_ref"], []).append(
                {
                    "state": t["state"],
                    "event_ref": t["event_ref"],
                    "thread_id": t["thread_id"],
                    "turn_id": t["turn_id"],
                    "decision_ref": t["decision_ref"],
                    "at": t["at"],
                }
            )
    facts_map = _facts_by_report(conn, run_id)
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        trans = transitions_by_ref.get(row["report_ref"], [])
        trans.sort(key=lambda entry: _STATE_ORDER.get(entry["state"], 99))
        item["transitions"] = trans
        item["facts"] = facts_map.get(row["report_ref"], _empty_facts_bundle())
        result.append(item)
    return result


# ---------------------------------------------------------------------------
# Branch-Adopted Governing Versions (TargetSpec / CandidateCohort / EvaluationCriteria)
# ---------------------------------------------------------------------------

def normalize_branch_id(branch_id: str | None) -> str:
    if not branch_id:
        return "run"
    text = str(branch_id).strip()
    if not text or text == "run":
        return "run"
    if text.startswith("branch:"):
        stripped = text.removeprefix("branch:").strip()
        return stripped or "run"
    return text


def _role_from_schema_or_text(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    low = value.strip().lower()
    if low in ("gx.research_conditions/1", "gx.glycosidase_activity_assay/1"):
        return "research_conditions"
    if low.startswith("gx.target_spec/") or low.startswith("gx.macrocycle.target_spec"):
        return "target_spec"
    if low.startswith("gx.candidate_cohort/") or low.startswith("gx.macrocycle.candidate_cohort"):
        return "candidate_cohort"
    if low.startswith("gx.evaluation_criteria/") or low.startswith("gx.macrocycle.evaluation_criteria"):
        return "evaluation_criteria"
    norm = low.replace("-", "_")
    if norm in ("target_spec", "gx_target_spec", "targetspec") or "target_spec" in norm:
        return "target_spec"
    if norm in ("candidate_cohort", "gx_candidate_cohort", "candidatecohort") or "candidate_cohort" in norm:
        return "candidate_cohort"
    if norm in ("evaluation_criteria", "gx_evaluation_criteria", "evaluationcriteria") or "evaluation_criteria" in norm:
        return "evaluation_criteria"
    return None


def classify_governing_artifact_role(
    conn: sqlite3.Connection,
    run_id: str,
    artifact_ref: str | None,
    *,
    input_role: str | None = None,
    assets: ArtifactService | None = None,
) -> str | None:
    """Classify whether an artifact/input plays a governing branch-adopted role."""
    if input_role:
        norm_in = str(input_role).strip().lower().replace("-", "_")
        if norm_in in ("target_spec", "gx_target_spec", "targetspec"):
            return "target_spec"
        if norm_in in ("candidate_cohort", "parent_cohort", "gx_candidate_cohort", "candidatecohort"):
            return "candidate_cohort"
        if norm_in in ("evaluation_criteria", "gx_evaluation_criteria", "evaluationcriteria"):
            return "evaluation_criteria"
    if not isinstance(artifact_ref, str) or not artifact_ref:
        return None
    meta = conn.execute(
        "SELECT kind,schema_ref,media_type,rel_path,bytes FROM artifacts "
        "WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
        (artifact_ref, run_id),
    ).fetchone()
    if meta is None:
        return None
    kind = (meta["kind"] or "").strip().lower()
    if kind in _NON_GOVERNING_ARTIFACT_KINDS:
        return None
    for candidate in (meta["schema_ref"], meta["kind"]):
        role = _role_from_schema_or_text(candidate)
        if role is not None:
            return role
    media = parsed_content_type(meta["media_type"]).get_content_type()
    rel_path = (meta["rel_path"] or "").lower()
    is_json = media == "application/json" or media.endswith("+json") or rel_path.endswith(".json")
    if is_json and (meta["bytes"] or 0) <= CONSTRAINT_JSON_MAX_BYTES:
        svc = assets if assets is not None else ArtifactService(conn)
        try:
            doc = svc.read_json(artifact_ref)
        except Exception:
            doc = None
        if isinstance(doc, dict):
            for field in ("schema", "schema_version", "kind"):
                role = _role_from_schema_or_text(doc.get(field))
                if role is not None:
                    return role
    return None


def has_embedded_evaluation_criteria(
    conn: sqlite3.Connection,
    run_id: str,
    artifact_ref: str | None,
    *,
    assets: ArtifactService | None = None,
) -> bool:
    """Return True iff artifact_ref is a gx.target_spec/2 JSON containing a non-empty embedded evaluation_criteria dict."""
    if not isinstance(artifact_ref, str) or not artifact_ref:
        return False
    meta = conn.execute(
        "SELECT media_type,rel_path,bytes FROM artifacts "
        "WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
        (artifact_ref, run_id),
    ).fetchone()
    if meta is None or (meta["bytes"] or 0) > CONSTRAINT_JSON_MAX_BYTES:
        return False
    media = parsed_content_type(meta["media_type"]).get_content_type()
    rel_path = (meta["rel_path"] or "").lower()
    if not (media == "application/json" or media.endswith("+json") or rel_path.endswith(".json")):
        return False
    svc = assets if assets is not None else ArtifactService(conn)
    try:
        doc = svc.read_json(artifact_ref)
    except Exception:
        return False
    if not isinstance(doc, dict):
        return False
    schema_name = str(doc.get("schema") or doc.get("schema_version") or "").strip().lower()
    if not (schema_name.startswith("gx.target_spec/2") or schema_name.startswith("gx.macrocycle.target_spec/2")):
        return False
    embedded = doc.get("evaluation_criteria")
    return isinstance(embedded, dict) and bool(embedded)


def record_explicit_governing_adoptions(
    tx: sqlite3.Connection,
    run_id: str,
    *,
    decision_ref: str,
    event_id: int,
    actor: str,
    adoptions: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Persist explicitly declared governing version adoptions and append v6.governing_version.adopted events."""
    from ..persistence import store

    if not _has_table(tx, "p0_branch_adopted_versions") or not adoptions:
        return []
    now = clock.now_iso()
    persisted: list[dict[str, Any]] = []
    for item in adoptions:
        norm_branch = normalize_branch_id(item["branch_id"])
        role = str(item["artifact_role"])
        ref = str(item["artifact_ref"])
        sha = str(item["artifact_sha256"])
        tx.execute(
            "INSERT INTO p0_branch_adopted_versions("
            "run_id,branch_id,artifact_role,artifact_ref,artifact_sha256,decision_ref,event_id,adopted_at"
            ") VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(run_id,branch_id,artifact_role) DO UPDATE SET "
            "artifact_ref=excluded.artifact_ref,"
            "artifact_sha256=excluded.artifact_sha256,"
            "decision_ref=excluded.decision_ref,"
            "event_id=excluded.event_id,"
            "adopted_at=excluded.adopted_at "
            "WHERE excluded.event_id >= p0_branch_adopted_versions.event_id",
            (run_id, norm_branch, role, ref, sha, decision_ref, int(event_id), now),
        )
        adoption_mode = str(item.get("adoption_mode") or "explicit")
        payload: dict[str, Any] = {
            "branch_id": norm_branch,
            "artifact_role": role,
            "artifact_ref": ref,
            "artifact_sha256": sha,
            "decision_ref": decision_ref,
            "decision_event_id": int(event_id),
            "adoption_mode": adoption_mode,
        }
        payload.update({k: item[k] for k in ("declared_scope", "declared_conditions") if k in item})
        if item.get("embedded_in_target_spec"):
            payload["embedded_in_target_spec"] = True
        adopt_event_id = None
        if _has_table(tx, "events"):
            adopt_event_id = store.append_event(
                tx,
                run_id=run_id,
                kind="v6.governing_version.adopted",
                actor=actor,
                subject_kind="branch",
                subject_id=norm_branch,
                payload=payload,
            )
        record = {
            "run_id": run_id,
            "branch_id": norm_branch,
            "artifact_role": role,
            "artifact_ref": ref,
            "artifact_sha256": sha,
            "decision_ref": decision_ref,
            "event_id": int(event_id),
            "adopted_at": now,
            "adoption_mode": adoption_mode,
        }
        if item.get("embedded_in_target_spec"):
            record["embedded_in_target_spec"] = True
        if adopt_event_id is not None:
            record["adoption_event_id"] = adopt_event_id
        persisted.append(record)
    return persisted


def record_branch_adopted_versions(
    tx: sqlite3.Connection,
    run_id: str,
    *,
    branch_id: str | None,
    decision_ref: str,
    event_id: int,
    artifact_refs: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Inspect cited artifacts in a committed decision and persist governing adopted versions."""
    if not _has_table(tx, "p0_branch_adopted_versions") or not artifact_refs:
        return {}
    norm_branch = normalize_branch_id(branch_id)
    assets = ArtifactService(tx)
    now = clock.now_iso()
    persisted: dict[str, dict[str, Any]] = {}
    for ref in dict.fromkeys(r for r in artifact_refs if isinstance(r, str) and r):
        role = classify_governing_artifact_role(tx, run_id, ref, assets=assets)
        if role is None:
            continue
        row = tx.execute(
            "SELECT sha256 FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
            (ref, run_id),
        ).fetchone()
        if row is None or not row["sha256"]:
            continue
        sha = row["sha256"]
        tx.execute(
            "INSERT INTO p0_branch_adopted_versions("
            "run_id,branch_id,artifact_role,artifact_ref,artifact_sha256,decision_ref,event_id,adopted_at"
            ") VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(run_id,branch_id,artifact_role) DO UPDATE SET "
            "artifact_ref=excluded.artifact_ref,"
            "artifact_sha256=excluded.artifact_sha256,"
            "decision_ref=excluded.decision_ref,"
            "event_id=excluded.event_id,"
            "adopted_at=excluded.adopted_at "
            "WHERE excluded.event_id >= p0_branch_adopted_versions.event_id",
            (run_id, norm_branch, role, ref, sha, decision_ref, int(event_id), now),
        )
        persisted[role] = {
            "run_id": run_id,
            "branch_id": norm_branch,
            "artifact_role": role,
            "artifact_ref": ref,
            "artifact_sha256": sha,
            "decision_ref": decision_ref,
            "event_id": int(event_id),
            "adopted_at": now,
        }
    return persisted


def adopted_branch_versions(
    conn: sqlite3.Connection,
    run_id: str,
    branch_id: str | None,
) -> dict[str, dict[str, Any]]:
    """Return governing adopted versions for `branch_id`, with 'run' fallback ONLY per un-overridden role."""
    if not _has_table(conn, "p0_branch_adopted_versions"):
        return {}
    raw_branch = str(branch_id).strip() if branch_id else "run"
    norm_branch = normalize_branch_id(branch_id)
    candidates = list(dict.fromkeys([raw_branch, norm_branch, "run"]))
    placeholders = ",".join("?" for _ in candidates)
    rows = conn.execute(
        f"SELECT * FROM p0_branch_adopted_versions WHERE run_id=? AND branch_id IN ({placeholders})",
        (run_id, *candidates),
    ).fetchall()
    if not rows:
        return {}
    # Precedence: exact raw_branch > normalized branch_id > 'run' fallback.
    priority = {scope: idx for idx, scope in enumerate(candidates)}
    best: dict[str, tuple[int, sqlite3.Row]] = {}
    for row in rows:
        role = row["artifact_role"]
        prio = priority.get(row["branch_id"], 99)
        if role not in best or prio < best[role][0]:
            best[role] = (prio, row)
    result: dict[str, dict[str, Any]] = {}
    for role, (_, row) in best.items():
        result[role] = {
            "run_id": row["run_id"],
            "branch_id": row["branch_id"],
            "effective_branch_id": norm_branch,
            "inherited_from_run": row["branch_id"] == "run" and norm_branch != "run",
            "artifact_role": role,
            "artifact_ref": row["artifact_ref"],
            "artifact_sha256": row["artifact_sha256"],
            "decision_ref": row["decision_ref"],
            "event_id": row["event_id"],
            "adopted_at": row["adopted_at"],
        }
    return result


# ---------------------------------------------------------------------------
# Pinned Handoff Header (<= 6 KB target, survives 64 KB brief truncation)
# ---------------------------------------------------------------------------

def _json_bytes(value: Any) -> int:
    return len(ids.canonical_json(value).encode("utf-8"))


def _excerpt(text: Any, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    clean = " ".join(text.split())
    raw = clean.encode("utf-8")
    if len(raw) <= limit:
        return clean
    if limit <= 3:
        return raw[:limit].decode("utf-8", errors="ignore")
    return raw[: limit - 3].decode("utf-8", errors="ignore") + "…"


def _compact_value(value: Any, *, max_list: int = 16, max_str: int = 120) -> Any:
    if isinstance(value, str):
        return _excerpt(value, max_str)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_compact_value(v, max_list=max_list, max_str=max_str) for v in value[:max_list]]
    if isinstance(value, dict):
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_list:
                break
            out[str(k)] = _compact_value(v, max_list=max_list, max_str=max_str)
        return out
    return _excerpt(str(value), max_str)


def _is_empty_constraint(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _scan_constraints(obj: Any, found: dict[str, Any], *, depth: int = 0, budget: list[int] | None = None) -> None:
    if budget is None:
        budget = [128]
    if depth > 4 or budget[0] <= 0:
        return
    budget[0] -= 1
    if isinstance(obj, dict):
        for key in CONSTRAINT_KEYS:
            if key not in obj or obj[key] is None:
                continue
            val = obj[key]
            existing = found.get(key)
            if key not in found or (_is_empty_constraint(existing) and not _is_empty_constraint(val)):
                if key == "forbidden_residues" and isinstance(val, list) and val:
                    found["forbidden_residues_count"] = len(val)
                elif key == "hotspot_residues" and isinstance(val, list) and val:
                    found["hotspot_residues_count"] = len(val)
                found[key] = _compact_value(val)
        for val in obj.values():
            if isinstance(val, (dict, list)):
                _scan_constraints(val, found, depth=depth + 1, budget=budget)
    elif isinstance(obj, list):
        for item in obj[:24]:
            if isinstance(item, (dict, list)):
                _scan_constraints(item, found, depth=depth + 1, budget=budget)


def _classify_named_artifact(kind: str | None, rel_path: str | None) -> str | None:
    text = f"{kind or ''} {rel_path or ''}".lower().replace("-", "_")
    if "target_spec" in text or "targetspec" in text:
        return "target_spec_ref"
    if "candidate_cohort" in text or "candidatecohort" in text:
        return "candidate_cohort_ref"
    return None


def _bundle_source_refs(bundle: Mapping[str, Any]) -> set[str]:
    """Collect every artifact reference cited as evidence basis anywhere in a report bundle."""
    refs: set[str] = set()
    for src in bundle.get("sources") or ():
        if isinstance(src, Mapping) and isinstance(src.get("artifact_ref"), str) and src["artifact_ref"]:
            refs.add(src["artifact_ref"])
    for ref in bundle.get("artifact_refs") or ():
        if isinstance(ref, str) and ref:
            refs.add(ref)
    for finding in bundle.get("findings") or ():
        if isinstance(finding, Mapping):
            for ref in finding.get("source_refs") or ():
                if isinstance(ref, str) and ref:
                    refs.add(ref)
    stmt = bundle.get("researcher_statement")
    if isinstance(stmt, Mapping):
        f = stmt.get("finding")
        if isinstance(f, Mapping):
            for ref in f.get("source_refs") or ():
                if isinstance(ref, str) and ref:
                    refs.add(ref)
    return refs


def _extract_constraints(
    conn: sqlite3.Connection,
    run_id: str,
    bundle: dict[str, Any],
    visible_refs: set[str],
    assets: ArtifactService,
    *,
    complete_basis: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    found: dict[str, Any] = {}
    critical_refs: list[str] = []
    # Only scan bundle-level synthesized fields when every artifact backing the report is
    # visible to this seat; otherwise extract strictly from individually authorized source artifacts.
    if complete_basis or not visible_refs:
        _scan_constraints(bundle, found)

    shas: dict[str, str] = {}
    if isinstance(found.get("artifact_shas"), dict):
        for k, v in found["artifact_shas"].items():
            key_str = str(k)
            if visible_refs and key_str.startswith("gxa_") and key_str not in visible_refs:
                continue
            shas[key_str] = str(v)

    source_refs = []
    for src in bundle.get("sources", ()):
        if isinstance(src, dict) and isinstance(src.get("artifact_ref"), str):
            out_names = " ".join(
                str(r.get("output_name"))
                for r in (src.get("receipts") or ())
                if isinstance(r, dict) and r.get("output_name")
            )
            source_refs.append((src["artifact_ref"], src.get("sha256"), src.get("kind"), out_names))
    for ref in bundle.get("artifact_refs", ()):
        if isinstance(ref, str) and not any(s[0] == ref for s in source_refs):
            source_refs.append((ref, None, None, ""))

    # Inspect newest source artifacts first so final adopted TargetSpec/CandidateCohort
    # artifacts take precedence over earlier drafts when both are listed in a report.
    ordered_sources = list(reversed(source_refs))
    inspected = 0
    for ref, sha, kind, out_names in ordered_sources:
        if visible_refs and ref not in visible_refs:
            continue
        meta = conn.execute(
            "SELECT kind,rel_path,media_type,bytes,sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?",
            (run_id, ref),
        ).fetchone()
        if meta is None:
            continue
        art_kind = meta["kind"] or kind
        art_sha = meta["sha256"] or sha
        tag = _classify_named_artifact(art_kind, f"{meta['rel_path'] or ''} {out_names}")
        if tag:
            found.setdefault(tag, ref)
            critical_refs.append(ref)
            if art_sha:
                shas.setdefault(ref, art_sha)
        media = parsed_content_type(meta["media_type"]).get_content_type()
        is_json = media == "application/json" or media.endswith("+json") or (meta["rel_path"] or "").lower().endswith(".json")
        if is_json and (meta["bytes"] or 0) <= CONSTRAINT_JSON_MAX_BYTES and inspected < 8:
            inspected += 1
            try:
                doc = assets.read_json(ref)
            except Exception:
                doc = None
            if isinstance(doc, (dict, list)):
                if not tag and isinstance(doc, dict):
                    doc_tag = _classify_named_artifact(
                        str(doc.get("schema") or doc.get("kind") or ""),
                        out_names,
                    )
                    if doc_tag:
                        found.setdefault(doc_tag, ref)
                        critical_refs.append(ref)
                        if art_sha:
                            shas.setdefault(ref, art_sha)
                before_snapshot = dict(found)
                _scan_constraints(doc, found)
                if found != before_snapshot:
                    critical_refs.append(ref)
                    if art_sha:
                        shas.setdefault(ref, art_sha)

    if "residue_offset" not in found:
        for alt_key in ("signal_peptide_offset", "uniprot_to_auth_offset"):
            if alt_key in found and found[alt_key] is not None:
                found.setdefault("residue_offset", found[alt_key])
                break
        if "residue_offset" not in found and isinstance(found.get("numbering"), dict):
            num_doc = found["numbering"]
            for alt_key in ("residue_offset", "signal_peptide_offset", "uniprot_to_auth_offset"):
                if alt_key in num_doc and num_doc[alt_key] is not None:
                    found.setdefault("residue_offset", num_doc[alt_key])
                    break

    if "closure_type" not in found and isinstance(found.get("design_constraints"), dict):
        chem = found["design_constraints"].get("chemistry")
        if chem is not None:
            found.setdefault("closure_type", chem)

    for key in ("target_spec_ref", "candidate_cohort_ref"):
        ref = found.get(key)
        if isinstance(ref, str):
            if visible_refs and ref.startswith("gxa_") and ref not in visible_refs:
                found.pop(key, None)
                continue
            if not visible_refs or ref in visible_refs:
                critical_refs.append(ref)
                if ref not in shas:
                    row = conn.execute(
                        "SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?",
                        (run_id, ref),
                    ).fetchone()
                    if row:
                        shas[ref] = row["sha256"]

    if shas:
        found["artifact_shas"] = _compact_value(shas, max_list=8, max_str=64)
    elif "artifact_shas" in found:
        found.pop("artifact_shas", None)
    return found, list(dict.fromkeys(critical_refs))


def _finding_excerpt(
    bundle: dict[str, Any],
    *,
    visible_refs: set[str] | None = None,
    complete_basis: bool = True,
) -> tuple[str, list[str]]:
    def _section_allowed(source_refs: Any) -> bool:
        if not visible_refs:
            return True
        if isinstance(source_refs, list) and source_refs:
            return all(isinstance(r, str) and r in visible_refs for r in source_refs)
        return complete_basis

    for finding in bundle.get("findings", ()):
        if isinstance(finding, dict) and isinstance(finding.get("text"), str) and finding["text"].strip():
            f_refs = finding.get("source_refs", [])
            if _section_allowed(f_refs):
                return _excerpt(finding["text"], 220), f_refs
    stmt = bundle.get("researcher_statement")
    if isinstance(stmt, dict):
        f = stmt.get("finding")
        if isinstance(f, dict) and isinstance(f.get("text"), str) and f["text"].strip():
            f_refs = f.get("source_refs", [])
            if _section_allowed(f_refs):
                return _excerpt(f["text"], 220), f_refs
    if complete_basis or not visible_refs:
        for gap in bundle.get("gaps", ()):
            if isinstance(gap, str) and gap.strip():
                return _excerpt(gap, 220), []
    return "", []


def _compact_commitment(item: Any) -> Any:
    if isinstance(item, dict):
        out = {}
        for key in ("id", "quantity", "minimum", "count", "unit", "status", "source", "text", "clause"):
            if key in item and item[key] is not None:
                out[key] = _excerpt(item[key], 140) if isinstance(item[key], str) else item[key]
        if out:
            return out
        return _compact_value(item, max_list=6, max_str=120)
    return _excerpt(str(item), 140)


def _compact_hypotheses(brief: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for route in brief.get("research_intents", ())[:8]:
        if not isinstance(route, dict):
            continue
        rid = str(route.get("intent") or route.get("route_intent") or "")
        if rid:
            seen_ids.add(rid)
        items.append(
            {
                "id": rid,
                "status": route.get("binding_state") or route.get("phase") or "open",
                "excerpt": _excerpt(route.get("question") or "", 140),
            }
        )
    if len(items) < 8:
        for claim in brief.get("claims", ()):
            if len(items) >= 8:
                break
            if not isinstance(claim, dict):
                continue
            maturity = claim.get("maturity") if isinstance(claim.get("maturity"), dict) else {}
            cid = str(claim.get("claim_revision_id") or claim.get("claim_ref") or claim.get("hypothesis_id") or "")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            items.append(
                {
                    "id": cid,
                    "status": maturity.get("stage") or claim.get("level") or "active",
                    "excerpt": _excerpt(claim.get("statement") or "", 140),
                }
            )
    if len(items) < 8:
        for branch in brief.get("branches", ()):
            if len(items) >= 8:
                break
            if not isinstance(branch, dict):
                continue
            hyp = branch.get("hypothesis")
            if not isinstance(hyp, str) or not hyp.strip():
                continue
            bid = str(branch.get("branch_id") or branch.get("branch") or "")
            if bid and bid in seen_ids:
                continue
            if bid:
                seen_ids.add(bid)
            items.append(
                {
                    "id": bid,
                    "status": str(branch.get("status") or "OPEN"),
                    "excerpt": _excerpt(hyp, 140),
                }
            )
    return items


def _compact_topics(
    brief: Mapping[str, Any],
    *,
    visible_refs: set[str] | None = None,
) -> list[dict[str, Any]]:
    topic_findings = brief.get("research_topic_findings") or ()
    peer_hints = brief.get("peer_hints") or ()
    raw = [*peer_hints, *topic_findings] if (peer_hints and topic_findings) else (topic_findings or peer_hints)
    items: list[dict[str, Any]] = []
    for entry in list(raw)[-6:]:
        if not isinstance(entry, dict):
            continue
        text = (
            entry.get("text")
            or entry.get("interpretation")
            or entry.get("question")
            or entry.get("summary")
            or entry.get("message")
            or entry.get("finding")
            or ""
        )
        if isinstance(text, dict):
            text = text.get("text") or ""
        compact = {
            "topic": _excerpt(entry.get("topic") or entry.get("hint_id") or "", 64),
            "excerpt": _excerpt(text, 140),
        }
        if entry.get("event_id") is not None:
            compact["event_id"] = entry["event_id"]
        if entry.get("source_refs"):
            s_refs = [
                r
                for r in entry["source_refs"][:2]
                if isinstance(r, str) and (not visible_refs or r in visible_refs)
            ]
            if s_refs:
                compact["source_refs"] = s_refs
        items.append(compact)
    return items


def fit_pinned_handoff_header(header: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Shrink a pinned handoff header deterministically to <= max_bytes without ever emptying it."""
    data = json.loads(ids.canonical_json(header))
    if _json_bytes(data) <= max_bytes:
        return data

    # 1. Trim older tail of signed_module_handoffs while keeping at least the newest entry.
    handoffs = data.get("signed_module_handoffs", [])
    while len(handoffs) > 1 and _json_bytes(data) > max_bytes:
        handoffs.pop()

    # 2. Trim topics, hypotheses, commitments from tail.
    for key in ("high_water_topics", "active_hypotheses", "quantitative_commitments"):
        lst = data.get(key, [])
        while lst and _json_bytes(data) > max_bytes:
            lst.pop()

    # 3. Compact excerpts and constraints inside remaining signed_module_handoffs.
    if _json_bytes(data) > max_bytes:
        for item in handoffs:
            if item.get("finding_excerpt"):
                item["finding_excerpt"] = _excerpt(item["finding_excerpt"], 80)
            if _json_bytes(data) <= max_bytes:
                break
    if _json_bytes(data) > max_bytes:
        for item in handoffs:
            constraints = item.get("structured_constraints")
            if isinstance(constraints, dict) and "artifact_shas" in constraints:
                constraints.pop("artifact_shas", None)
            if _json_bytes(data) <= max_bytes:
                break
    if _json_bytes(data) > max_bytes:
        for item in handoffs:
            if item.get("structured_constraints"):
                item["structured_constraints"] = {
                    k: v
                    for k, v in item["structured_constraints"].items()
                    if k in (
                        "target_spec_ref",
                        "candidate_cohort_ref",
                        "residue_offset",
                        "closure_type",
                        "forbidden_residues_count",
                        "hotspot_residues_count",
                        "forbidden_clearance_angstrom",
                    )
                }
            if _json_bytes(data) <= max_bytes:
                break

    # 4. Shorten goal excerpt if still above budget.
    if _json_bytes(data) > max_bytes and data.get("goal_excerpt"):
        data["goal_excerpt"] = _excerpt(data["goal_excerpt"], 120)
    if _json_bytes(data) > max_bytes and data.get("goal_excerpt"):
        data["goal_excerpt"] = _excerpt(data["goal_excerpt"], 48)

    # 5. Trim non-first pinned_evidence_refs only as last resort.
    refs = data.get("pinned_evidence_refs", [])
    while len(refs) > 1 and _json_bytes(data) > max_bytes:
        refs.pop()
    if _json_bytes(data) > max_bytes:
        for item in handoffs:
            item["finding_excerpt"] = ""
            item.pop("finding_source_refs", None)
            item["structured_constraints"] = {}
            if _json_bytes(data) <= max_bytes:
                break

    return data


def build_pinned_handoff_header(
    conn: sqlite3.Connection,
    run_id: str,
    scope: str,
    brief: dict[str, Any],
    *,
    through_cursor: int | None = None,
    upstream_report_refs: Iterable[str] = (),
    extra_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact, bounded (<= 6 KB) pinned handoff header for Lead or Module briefs."""
    visible_refs = {r for r in brief.get("evidence_refs", ()) if isinstance(r, str) and r}
    upstream_refs = {r for r in (upstream_report_refs or ()) if isinstance(r, str) and r}
    pinned_refs: list[str] = []
    signed_handoffs: list[dict[str, Any]] = []
    assets = ArtifactService(conn)
    bundle_cache: dict[str, dict[str, Any]] = {}

    def _load_bundle(ref: str) -> dict[str, Any]:
        if ref in bundle_cache:
            return bundle_cache[ref]
        loaded_bundle: dict[str, Any] = {}
        try:
            loaded = assets.read_json(ref)
            if isinstance(loaded, dict):
                loaded_bundle = loaded
        except Exception:
            loaded_bundle = {}
        bundle_cache[ref] = loaded_bundle
        return loaded_bundle

    # Identify reports authorized for this scope.
    report_rows: list[tuple[str, str, set[str], bool]] = []  # (module_instance_id, report_ref, basis_refs, explicit)
    if _has_table(conn, "v62_module_reports") and _has_table(conn, "v62_modules"):
        if scope == "run":
            from . import v62_reports

            for row in v62_reports._released_rows(conn, run_id, through_cursor):
                rcpt = {}
                if row["receipt_json"]:
                    try:
                        rcpt = json.loads(row["receipt_json"])
                    except ValueError:
                        rcpt = {}
                basis = {s for s in (rcpt.get("source_refs") or ()) if isinstance(s, str) and s}
                report_rows.append((row["module_instance_id"], row["report_ref"], basis, True))
        elif scope.startswith("module:"):
            own_mid = scope.removeprefix("module:")
            own_mod = conn.execute(
                "SELECT module_instance_id,goal_version,grant_json FROM v62_modules "
                "WHERE run_id=? AND module_instance_id=?",
                (run_id, own_mid),
            ).fetchone()
            own_grant = {}
            if own_mod and own_mod["grant_json"]:
                try:
                    own_grant = json.loads(own_mod["grant_json"])
                except ValueError:
                    own_grant = {}
            own_isolated = own_grant.get("communication") == "isolated"
            own_goal_version = own_mod["goal_version"] if own_mod else brief.get("goal_version")
            # Separate true whole-report grants (in visible_refs) from single-artifact provenance
            # pointers (upstream_report_refs from publication.report_ref). A provenance pointer is
            # NEVER a whole-report grant and MUST pass both-sides isolation, goal_version, cursor,
            # and per-section complete-basis checks.
            seen_reports: set[str] = set()
            if visible_refs or upstream_refs:
                for row in conn.execute(
                    "SELECT r.module_instance_id,r.report_ref,r.receipt_json,m.goal_version,m.grant_json "
                    "FROM v62_module_reports r JOIN v62_modules m USING(module_instance_id,run_id) "
                    "WHERE r.run_id=? ORDER BY r.rowid",
                    (run_id,),
                ):
                    r_mid = row["module_instance_id"]
                    r_ref = row["report_ref"]
                    if not r_ref or r_ref in seen_reports:
                        continue
                    rcpt = {}
                    if row["receipt_json"]:
                        try:
                            rcpt = json.loads(row["receipt_json"])
                        except ValueError:
                            rcpt = {}
                    ev_id = rcpt.get("event_id")
                    if ev_id is None and through_cursor is not None and _has_table(conn, "events"):
                        ev_row = conn.execute(
                            "SELECT MAX(event_id) FROM events WHERE run_id=? AND subject_id=? "
                            "AND json_extract(payload_json,'$.report_ref')=?",
                            (run_id, r_mid, r_ref),
                        ).fetchone()
                        if ev_row and ev_row[0] is not None:
                            ev_id = int(ev_row[0])
                    explicitly_granted = r_ref in visible_refs
                    provenance_hint = r_ref in upstream_refs
                    if through_cursor is not None and type(ev_id) is int and ev_id > through_cursor:
                        continue
                    rcpt_sources = {
                        s for s in (rcpt.get("source_refs") or ()) if isinstance(s, str) and s
                    }
                    b_doc = _load_bundle(r_ref)
                    all_sources = rcpt_sources | (_bundle_source_refs(b_doc) if b_doc else set())
                    matched = explicitly_granted
                    if not matched and (visible_refs or provenance_hint) and r_mid != own_mid:
                        # Both sibling discovery AND single-artifact provenance hints MUST satisfy:
                        # both sides non-isolated, matching goal_version, and at least one authorized
                        # section/artifact (per-section complete-basis trimming below drops any
                        # section citing an ungranted artifact and omits the entry if empty).
                        author_grant = {}
                        if row["grant_json"]:
                            try:
                                author_grant = json.loads(row["grant_json"])
                            except ValueError:
                                author_grant = {}
                        author_isolated = author_grant.get("communication") == "isolated"
                        if (
                            not own_isolated
                            and not author_isolated
                            and (own_goal_version is None or row["goal_version"] == own_goal_version)
                            and (provenance_hint or all_sources.intersection(visible_refs))
                        ):
                            matched = True
                    if matched:
                        seen_reports.add(r_ref)
                        report_rows.append((r_mid, r_ref, all_sources, explicitly_granted))

    handoff_index = {h["report_ref"]: h for h in report_handoffs(conn, run_id)}

    # Order newest reports first so tail-trimming keeps the freshest handoffs.
    for mid, report_ref, row_basis, explicitly_granted in reversed(report_rows):
        mod = conn.execute(
            "SELECT module_instance_id,module_id,scope,status FROM v62_modules "
            "WHERE run_id=? AND module_instance_id=?",
            (run_id, mid),
        ).fetchone()
        if mod is None:
            continue
        persisted = handoff_index.get(report_ref)
        if persisted:
            pool_id = persisted.get("pool_id")
            seat_category = persisted.get("seat_category")
            provider = persisted.get("provider")
            model = persisted.get("model")
            handoff_state = persisted.get("handoff_state") or "REPORT_DELIVERED"
            report_status = persisted.get("report_status") or mod["status"]
        else:
            pool_id, seat_category, provider, model = _module_seat_meta(conn, run_id, mod["scope"])
            handoff_state = "REPORT_DELIVERED"
            report_status = mod["status"]

        bundle = _load_bundle(report_ref)
        report_basis = row_basis | (_bundle_source_refs(bundle) if bundle else set())
        complete_basis = (not visible_refs) or (not report_basis) or (report_basis <= visible_refs)
        constraints, critical = _extract_constraints(
            conn, run_id, bundle, visible_refs, assets, complete_basis=complete_basis
        )
        excerpt, finding_refs = _finding_excerpt(
            bundle, visible_refs=visible_refs, complete_basis=complete_basis
        )
        # If a non-explicit sibling report has zero complete-basis authorized findings, constraints,
        # or delivered artifacts for this seat, omit it completely rather than leaking an empty shell.
        if not explicitly_granted and not complete_basis and not (excerpt or constraints or critical):
            continue
        entry = {
            "module_instance_id": mid,
            "module_id": mod["module_id"],
            "report_ref": report_ref,
            "report_status": bundle.get("status") or report_status,
            "handoff_state": handoff_state,
            "pool_id": pool_id,
            "seat_category": seat_category,
            "provider": provider,
            "model": model,
            "finding_excerpt": excerpt,
            "structured_constraints": constraints,
        }
        cited = [ref for ref in finding_refs if not visible_refs or ref in visible_refs]
        if cited:
            entry["finding_source_refs"] = cited
        signed_handoffs.append(entry)
        if not visible_refs or report_ref in visible_refs:
            pinned_refs.append(report_ref)
        pinned_refs.extend(critical)

    # Also pin any directly granted TargetSpec / CandidateCohort material in this brief.
    for material in brief.get("materials", ()):
        if not isinstance(material, dict):
            continue
        ref = material.get("artifact_ref")
        if not isinstance(ref, str) or (visible_refs and ref not in visible_refs):
            continue
        tag = _classify_named_artifact(material.get("role") or material.get("kind"), material.get("name"))
        if tag:
            pinned_refs.append(ref)

    context_view: dict[str, Any] = dict(brief)
    if isinstance(extra_context, Mapping):
        for ctx_key in (
            "quantitative_commitments",
            "research_intents",
            "claims",
            "branches",
            "research_topic_findings",
            "peer_hints",
        ):
            if extra_context.get(ctx_key):
                if ctx_key == "branches":
                    existing_branches = list(context_view.get("branches") or ())
                    has_hyp = any(isinstance(b, dict) and b.get("hypothesis") for b in existing_branches)
                    if not has_hyp:
                        context_view["branches"] = [*existing_branches, *list(extra_context["branches"])]
                elif not context_view.get(ctx_key):
                    context_view[ctx_key] = extra_context[ctx_key]

    header = {
        "goal_version": brief.get("goal_version"),
        **({"snapshot_head_seq": brief["snapshot_head_seq"]} if type(brief.get("snapshot_head_seq")) is int else {}),
        "goal_excerpt": _excerpt(brief.get("goal") or "", 360),
        "quantitative_commitments": [
            _compact_commitment(c) for c in (context_view.get("quantitative_commitments") or ())[:6]
        ],
        "active_hypotheses": _compact_hypotheses(context_view),
        "high_water_topics": _compact_topics(context_view, visible_refs=visible_refs),
        "signed_module_handoffs": signed_handoffs,
        "pinned_evidence_refs": list(dict.fromkeys(pinned_refs)),
    }
    return fit_pinned_handoff_header(header, HEADER_MAX_BYTES)
