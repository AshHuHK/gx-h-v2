"""Read a compact operator view of a study without advancing its driver."""
from ..persistence import store
from . import meter_limits, seat_routing, v6_goal, workspace


def _token_budget(conn, run):
    allocation = workspace.budget_summary(conn)
    workspace_ref = allocation["budget_ref"] if allocation else None
    scopes = []
    for risk in meter_limits.scopes(conn, run["run_id"], run["budget_ref"]):
        limit = risk["hard_tokens"]
        if limit is None:
            continue
        ref = risk["scope"]
        if ref == run["budget_ref"]:
            scope = "run"
        elif ref == workspace_ref:
            scope = "workspace"
        elif ref.startswith("intent:"):
            scope = "project_intent"
        elif ref.startswith("project:"):
            scope = "project"
        else:
            scope = "parent"
        scopes.append({
            "scope": scope, "reference": ref, "limit": limit,
            "settled_tokens": risk["settled_tokens"], "reserved_tokens": risk["reserved_tokens"],
            "ledger_remaining": limit - risk["settled_tokens"] - risk["reserved_tokens"],
            "observed_plus_settled": risk["observed_plus_settled"],
            "unfunded_closed_thread_tokens": risk["unfunded_closed_thread_tokens"],
            "hard_limit_remaining": limit - risk["observed_plus_settled"],
            "available_to_reserve": risk["available_tokens"],
        })
    return {"scopes": scopes, "workspace_unallocated_tokens": (
        allocation["unallocated"].get("tokens") if allocation else None)}


def summarize(conn, run):
    rid = run["run_id"]
    conn.execute("SAVEPOINT p0_status_summary")
    try:
        # A selected run may have changed since the operator's project scope was checked.
        run = workspace.find_run(conn, run_id=rid)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('v6_goals','v62_modules','v62_module_reports','p0_meter_turns')")}
        goal = (conn.execute("SELECT status,stop_decision_ref FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
                if "v6_goals" in tables else None)
        jobs = dict(conn.execute("SELECT status,count(*) FROM jobs WHERE run_id=? GROUP BY status", (rid,)))
        result = {"project": run["project_ref"], "run_id": rid, "status": run["status"],
                  "goal_status": goal["status"] if goal else None,
                  "stop_decision_ref": goal["stop_decision_ref"] if goal else None,
                  "jobs": jobs}
        if "v62_modules" in tables and "v62_module_reports" in tables:
            result["modules"] = {
                "by_status": dict(conn.execute(
                    "SELECT status,count(*) FROM v62_modules WHERE run_id=? GROUP BY status", (rid,))),
                "reports_published": conn.execute(
                    "SELECT count(*) FROM v62_module_reports WHERE run_id=?", (rid,)).fetchone()[0],
                "outstanding": [dict(r) for r in conn.execute(
                    "SELECT module_instance_id,focus,expected_delivery FROM v62_modules "
                    "WHERE run_id=? AND status='OPEN' ORDER BY rowid", (rid,))],
            }
            if goal and goal["status"] == "OPEN" and run["status"] == "ACTIVE":
                if wait := v6_goal.waiting_for(conn, rid):
                    result["waiting_for"] = wait
        pause = store.loads(run, "paused_json") or {}
        if run["status"] == "PAUSED":
            result["pause"] = {k: pause[k] for k in ("reason", "at", "continue_from") if k in pause}
            if (pause.get("reason") == "budget_exhausted: " + meter_limits.HARD_TOKEN_REASON
                    and "p0_meter_turns" in tables and run["budget_ref"]):
                result["pause"]["token_budget"] = _token_budget(conn, run)
        handoffs = seat_routing.report_handoffs(conn, rid)
        by_state = {state: 0 for state in seat_routing.HANDOFF_STATES}
        for item in handoffs:
            state = item.get("handoff_state")
            if state in by_state:
                by_state[state] += 1
        result["report_handoffs"] = {"by_state": by_state, "total": len(handoffs), "records": handoffs}
        result["seats_by_pool"] = seat_routing.seats_by_pool(conn, rid)
        return result
    finally:
        conn.execute("RELEASE p0_status_summary")
