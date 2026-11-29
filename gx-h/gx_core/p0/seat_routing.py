"""Persistent dual-pool seat routing, 3-state report handoffs, and pinned handoff headers."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..hostobs import host_policy

HANDOFF_STATES = ("REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED")
_STATE_ORDER = {state: idx for idx, state in enumerate(HANDOFF_STATES)}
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


def record_lead_read(
    tx: sqlite3.Connection,
    run_id: str,
    report_refs,
    *,
    task_id: str | None = None,
    thread_id: str | None = None,
    turn_id: str | None = None,
    event_ref: str | int | None = None,
) -> list[str]:
    if not report_refs or not _has_table(tx, "p0_report_handoffs"):
        return []
    refs = [r for r in dict.fromkeys(report_refs) if isinstance(r, str) and r]
    if not refs:
        return []
    placeholders = ",".join("?" for _ in refs)
    rows = tx.execute(
        f"SELECT report_ref,module_instance_id FROM p0_report_handoffs "
        f"WHERE run_id=? AND report_ref IN ({placeholders})",
        (run_id, *refs),
    ).fetchall()
    if not rows:
        return []
    now = clock.now_iso()
    event_text = None if event_ref is None else str(event_ref)
    updated: list[str] = []
    has_transitions = _has_table(tx, "p0_report_handoff_transitions")
    for row in rows:
        ref = row["report_ref"]
        mid = row["module_instance_id"]
        tx.execute(
            "UPDATE p0_report_handoffs SET "
            "handoff_state=CASE WHEN handoff_state='REPORT_DELIVERED' THEN 'LEAD_READ' ELSE handoff_state END,"
            "read_task_id=coalesce(read_task_id,?),"
            "read_thread_id=coalesce(read_thread_id,?),"
            "read_turn_id=coalesce(read_turn_id,?),"
            "read_event_id=coalesce(read_event_id,?),"
            "read_at=coalesce(read_at,?) "
            "WHERE run_id=? AND report_ref=?",
            (task_id, thread_id, turn_id, event_text, now, run_id, ref),
        )
        if has_transitions:
            tx.execute(
                "INSERT OR IGNORE INTO p0_report_handoff_transitions("
                "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
                ") VALUES(?,?,?,'LEAD_READ',?,?,?,NULL,?)",
                (run_id, ref, mid, event_text, thread_id, turn_id, now),
            )
        updated.append(ref)
    return updated


def record_lead_adopted(
    tx: sqlite3.Connection,
    run_id: str,
    cited_refs,
    *,
    decision_ref: str,
    event_id: int,
) -> list[str]:
    if not cited_refs or not _has_table(tx, "p0_report_handoffs"):
        return []
    cited = {r for r in cited_refs if isinstance(r, str) and r}
    if not cited:
        return []
    rows = tx.execute(
        "SELECT h.report_ref,h.module_instance_id,r.receipt_json "
        "FROM p0_report_handoffs h "
        "LEFT JOIN v62_module_reports r ON r.run_id=h.run_id AND r.report_ref=h.report_ref "
        "WHERE h.run_id=?",
        (run_id,),
    ).fetchall()
    if not rows:
        return []
    now = clock.now_iso()
    event_text = str(event_id)
    has_transitions = _has_table(tx, "p0_report_handoff_transitions")
    adopted: list[str] = []
    for row in rows:
        ref = row["report_ref"]
        mid = row["module_instance_id"]
        matched = ref in cited
        if not matched and row["receipt_json"]:
            try:
                receipt = json.loads(row["receipt_json"])
            except ValueError:
                receipt = {}
            sources = set(receipt.get("source_refs") or ())
            if sources.intersection(cited):
                matched = True
        if not matched:
            continue
        tx.execute(
            "UPDATE p0_report_handoffs SET "
            "handoff_state='LEAD_ADOPTED',"
            "read_at=coalesce(read_at,?),"
            "adopted_decision_ref=coalesce(adopted_decision_ref,?),"
            "adopted_event_id=coalesce(adopted_event_id,?),"
            "adopted_at=coalesce(adopted_at,?) "
            "WHERE run_id=? AND report_ref=?",
            (now, decision_ref, event_id, now, run_id, ref),
        )
        if has_transitions:
            tx.execute(
                "INSERT OR IGNORE INTO p0_report_handoff_transitions("
                "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
                ") VALUES(?,?,?,'LEAD_READ',?,NULL,NULL,?,?)",
                (run_id, ref, mid, event_text, decision_ref, now),
            )
            tx.execute(
                "INSERT OR IGNORE INTO p0_report_handoff_transitions("
                "run_id,report_ref,module_instance_id,state,event_ref,thread_id,turn_id,decision_ref,at"
                ") VALUES(?,?,?,'LEAD_ADOPTED',?,NULL,NULL,?,?)",
                (run_id, ref, mid, event_text, decision_ref, now),
            )
        adopted.append(ref)
    return adopted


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
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        trans = transitions_by_ref.get(row["report_ref"], [])
        trans.sort(key=lambda entry: _STATE_ORDER.get(entry["state"], 99))
        item["transitions"] = trans
        result.append(item)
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


def _extract_constraints(
    conn: sqlite3.Connection,
    run_id: str,
    bundle: dict[str, Any],
    visible_refs: set[str],
    assets: ArtifactService,
) -> tuple[dict[str, Any], list[str]]:
    found: dict[str, Any] = {}
    critical_refs: list[str] = []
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
        media = (meta["media_type"] or "").partition(";")[0].strip().lower()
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


def _finding_excerpt(bundle: dict[str, Any]) -> str:
    for finding in bundle.get("findings", ()):
        if isinstance(finding, dict) and isinstance(finding.get("text"), str) and finding["text"].strip():
            return _excerpt(finding["text"], 220)
    stmt = bundle.get("researcher_statement")
    if isinstance(stmt, dict):
        f = stmt.get("finding")
        if isinstance(f, dict) and isinstance(f.get("text"), str) and f["text"].strip():
            return _excerpt(f["text"], 220)
    for gap in bundle.get("gaps", ()):
        if isinstance(gap, str) and gap.strip():
            return _excerpt(gap, 220)
    return ""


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
    report_rows: list[tuple[str, str]] = []  # (module_instance_id, report_ref)
    if _has_table(conn, "v62_module_reports") and _has_table(conn, "v62_modules"):
        if scope == "run":
            from . import v62_reports

            for row in v62_reports._released_rows(conn, run_id, through_cursor):
                report_rows.append((row["module_instance_id"], row["report_ref"]))
        elif scope.startswith("module:"):
            own_mid = scope.removeprefix("module:")
            explicit_report_refs = visible_refs | upstream_refs
            seen_reports: set[str] = set()
            if explicit_report_refs or visible_refs:
                for row in conn.execute(
                    "SELECT module_instance_id,report_ref,receipt_json FROM v62_module_reports "
                    "WHERE run_id=? ORDER BY rowid",
                    (run_id,),
                ):
                    r_mid = row["module_instance_id"]
                    r_ref = row["report_ref"]
                    if not r_ref or r_ref in seen_reports:
                        continue
                    matched = r_ref in explicit_report_refs
                    if not matched and visible_refs and r_mid != own_mid:
                        if row["receipt_json"]:
                            try:
                                rcpt = json.loads(row["receipt_json"])
                            except ValueError:
                                rcpt = {}
                            rcpt_sources = {
                                s for s in (rcpt.get("source_refs") or ()) if isinstance(s, str) and s
                            }
                            if rcpt_sources.intersection(visible_refs):
                                matched = True
                        if not matched:
                            b_doc = _load_bundle(r_ref)
                            if b_doc:
                                b_refs = {
                                    src["artifact_ref"]
                                    for src in (b_doc.get("sources") or ())
                                    if isinstance(src, dict) and isinstance(src.get("artifact_ref"), str)
                                }
                                b_refs.update(
                                    ref
                                    for ref in (b_doc.get("artifact_refs") or ())
                                    if isinstance(ref, str) and ref
                                )
                                if b_refs.intersection(visible_refs):
                                    matched = True
                    if matched:
                        seen_reports.add(r_ref)
                        report_rows.append((r_mid, r_ref))

    handoff_index = {h["report_ref"]: h for h in report_handoffs(conn, run_id)}

    # Order newest reports first so tail-trimming keeps the freshest handoffs.
    for mid, report_ref in reversed(report_rows):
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
        constraints, critical = _extract_constraints(conn, run_id, bundle, visible_refs, assets)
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
            "finding_excerpt": _finding_excerpt(bundle),
            "structured_constraints": constraints,
        }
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
