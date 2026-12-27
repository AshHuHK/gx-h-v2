"""Local previews and decisions for Run funding, physical workspaces and project Intent."""
import json

from .. import budgets
from ..budgets.allotment import set_run_limit
from ..domain import ids
from ..errors import BudgetExceeded, PermissionDenied, SchemaInvalid, StaleRevision
from ..governance import approvals
from ..persistence import store
from . import intent, intent_text, workspace


def pending(conn, rid):
    rows = conn.execute("""
        SELECT m.message_id,m.result_json FROM p0_operator_messages m
        WHERE m.run_id=? AND json_extract(m.action_json,'$.kind')='budget_preview'
          AND json_extract(m.result_json,'$.budget_scope') IN ('run','workspace') AND NOT EXISTS
          (SELECT 1 FROM events e WHERE e.run_id=m.run_id AND e.subject_id=m.message_id
           AND e.kind IN ('p0.operator.budget_applied','p0.operator.budget_declined')) ORDER BY m.rowid""", (rid,))
    return [{"message_id": row["message_id"], "result": json.loads(row["result_json"])} for row in rows]


def mark_displayed(conn, shown):
    with store.transaction(conn):
        for mid, result in shown:
            if result.get("budget_scope") not in ("run", "workspace"):
                continue
            row = conn.execute("SELECT run_id,result_json FROM p0_operator_messages WHERE message_id=? "
                               "AND json_extract(action_json,'$.kind')='budget_preview'", (mid,)).fetchone()
            if not row or not row["result_json"] or json.loads(row["result_json"]) != result:
                continue
            rid = row["run_id"]
            if conn.execute("SELECT 1 FROM events WHERE run_id=? AND subject_id=? "
                            "AND kind='p0.operator.budget_displayed'", (rid, mid)).fetchone():
                continue
            position = conn.execute("SELECT max(rowid) FROM p0_operator_messages WHERE run_id=?", (rid,)).fetchone()[0]
            store.append_event(conn, kind="p0.operator.budget_displayed", run_id=rid, subject_kind="operator_input",
                               subject_id=mid, actor="operator-client", payload={"position": position,
                               "preview_sha256": result["preview_sha256"]})


def _binding(conn, run, resource, budget_ref=None):
    budget_ref = budget_ref or run["budget_ref"]
    row = conn.execute("SELECT * FROM budgets WHERE budget_ref=?", (budget_ref,)).fetchone()
    if row is None:
        raise SchemaInvalid("This run has no recorded budget allocation")
    limits = store.loads(row, "limits_json")
    if resource not in limits:
        raise SchemaInvalid("The run allocation has no such resource line")
    event = conn.execute("""
        SELECT max(event_id) FROM events WHERE subject_kind='budget' AND subject_id=? AND
        (kind IN ('budget.created','budget.child_opened') OR
         (kind IN ('budget.raised','budget.allotment_changed') AND json_extract(payload_json,'$.key')=?) OR
         (kind='budget.tightened' AND EXISTS(SELECT 1 FROM json_each(payload_json,'$.limits') WHERE key=?)))""",
        (budget_ref, resource, resource)).fetchone()
    return {"run_id": run["run_id"], "budget_ref": budget_ref, "resource": resource,
            "current_limit": limits[resource], "previous_event": event[0], "parent_budget_ref": row["parent_ref"]}, row


def _funding_plan(conn, run, scope, key, target, run_target=None):
    if scope == "run":
        selected, row = _binding(conn, run, key)
        return {**selected, "new_limit": target}, row
    workspace_row = conn.execute("""SELECT w.workspace_id,w.budget_ref,b.parent_ref FROM p0_workspace w
        JOIN p0_workspace_runs m USING(workspace_id) JOIN budgets b ON b.budget_ref=?
        WHERE m.run_id=? AND w.project_ref=?""", (run["budget_ref"], run["run_id"], run["project_ref"])).fetchone()
    if not workspace_row or workspace_row["budget_ref"] not in (run["budget_ref"], workspace_row["parent_ref"]):
        raise SchemaInvalid("Select a member Run funded by the requested physical workspace")
    root, row = _binding(conn, run, key, workspace_row["budget_ref"])
    if root["parent_budget_ref"] is not None:
        raise SchemaInvalid("The physical workspace must be the root of the selected Run's allocation")
    plan = {**root, "new_limit": target, "budget_scope": "workspace", "workspace_id": workspace_row["workspace_id"],
            "project_ref": run["project_ref"], "selected_run_budget_ref": run["budget_ref"]}
    if run_target is not None:
        selected, _ = _binding(conn, run, key)
        if selected["parent_budget_ref"] != root["budget_ref"]:
            raise SchemaInvalid("A separate Run allotment requires a child of the selected workspace budget")
        plan["run_allotment"] = {**selected, "new_limit": run_target}
    return plan, row


def _workspace_capacity(conn, run, plan):
    key, target = plan["resource"], plan["new_limit"]
    if plan["current_limit"] <= 0 or target <= plan["current_limit"]:
        raise BudgetExceeded("Workspace funding increases an existing positive resource line")
    supported, _, reasons = budgets.increase_condition(conn, budgets.increase_subject(plan["budget_ref"], key, target),
                                                       {"key": key, "limit": target})
    if not supported:
        raise BudgetExceeded("Workspace funding must fit the configured site profile", details={"reasons": reasons})
    summary = workspace.budget_summary(conn)
    if target < summary["spent"][key] + summary["reserved"][key]:
        raise BudgetExceeded("The workspace limit must cover its current spending and work reservations")
    child = plan.get("run_allotment")
    if child is None:
        return summary
    if budgets._funding_state(conn, child["budget_ref"]) != budgets.HELD:
        raise BudgetExceeded("The selected Run needs an open funding hold for a joint increase")
    run_target, current = child["new_limit"], child["current_limit"]
    run_inputs = store.loads(run, "inputs_json", {}).get("inputs", {})
    spec = run_inputs.get("p0_spec", {})
    ceiling = budgets.profile(run_inputs.get("budget_profile") or spec.get("budget_profile", "p0"))["limits"].get(key, 0)
    if current <= 0 or not current <= run_target <= ceiling:
        raise BudgetExceeded("The requested Run allotment must retain current funding and fit its configured profile")
    new_unallocated = summary["unallocated"][key] + target - plan["current_limit"]
    if run_target - current > new_unallocated:
        raise BudgetExceeded("The workspace increase cannot fund this Run while preserving other allocations")
    return summary


def _preview(ctx, run, mid, action):
    key, target = action["resource"], action["limit"]
    if action.get("budget_scope", "run") == "project":
        value = {"resource": key, "max": target}
        if key in intent.NATIVE_UNITS:
            value["unit"] = intent.NATIVE_UNITS[key]
        prepared = intent_text._single_edit(ctx.conn, run["run_id"], "resource_limit", value, key, resource=key)
        if prepared.get("kind") != "change":
            return prepared
        return intent._apply_local(ctx.conn, run["run_id"], mid, prepared, force_preview=True)
    scope = action.get("budget_scope", "run")
    plan, row = _funding_plan(ctx.conn, run, scope, key, target, action.get("run_limit"))
    usage = {}
    if scope == "workspace":
        summary = _workspace_capacity(ctx.conn, run, plan)
        spent, held = summary["spent"][key], summary["reserved"][key]
        usage["unallocated"] = summary["unallocated"][key]
        if key == "tokens":
            from . import meter_limits
            physical = next(meter_limits.scopes(ctx.conn, run["run_id"], plan["budget_ref"]))
            usage["observed_plus_settled"] = physical["observed_plus_settled"]
            usage["native_available_tokens"] = physical["available_tokens"]
    else:
        held = store.loads(row, "reserved_json", {}).get(key, 0)
        spent = store.loads(row, "spent_json", {}).get(key, 0)
        if target < spent + held:
            raise BudgetExceeded("A run allocation preserves spent and reserved funds. Use a project scope limit "
                                 "to stop new expenditure prospectively while preserving these funds.",
                                 details={"spent": spent, "reserved": held, "requested": target})
    return {"status": "awaiting_confirmation", "budget_scope": scope, "preview_id": mid, "preview": plan,
            "preview_sha256": ids.sha256_of_obj({"message_id": mid, **plan}), "spent": spent, "reserved": held, **usage}


def _displayed_plan(conn, rid, mid, preview_id, digest, decision="budget_apply"):
    row = conn.execute("""
        SELECT p.result_json FROM p0_operator_messages p JOIN p0_operator_messages a ON a.run_id=p.run_id
        JOIN events e ON e.run_id=p.run_id AND e.subject_id=p.message_id AND e.kind='p0.operator.budget_displayed'
        WHERE p.run_id=? AND p.message_id=? AND a.message_id=? AND a.rowid>json_extract(e.payload_json,'$.position')
          AND json_extract(p.action_json,'$.kind')='budget_preview' AND json_extract(p.result_json,'$.budget_scope') IN ('run','workspace')
          AND json_extract(p.result_json,'$.preview_sha256')=? AND json_extract(e.payload_json,'$.preview_sha256')=?
          AND json_extract(a.action_json,'$.kind')=? AND json_extract(a.action_json,'$.preview_id')=?
          AND json_extract(a.action_json,'$.preview_sha256')=? AND a.rejected IS NULL AND a.result_json IS NULL
          AND NOT EXISTS(SELECT 1 FROM events c WHERE c.run_id=p.run_id AND c.subject_id=p.message_id
                         AND c.kind IN ('p0.operator.budget_applied','p0.operator.budget_declined'))""",
        (rid, preview_id, mid, digest, digest, decision, preview_id, digest)).fetchone()
    if row:
        return json.loads(row["result_json"])["preview"]


def allows_grant(ctx, approval_id, mid):
    """Existing approvals owner verifies the subject of a displayed local budget authorization."""
    from .operator import authorized
    if not mid or ctx.tool != "gx_p0_operator":
        return False
    row = ctx.conn.execute("SELECT * FROM approvals WHERE approval_id=? AND action_kind=? AND status='PENDING'",
                           (approval_id, budgets.INCREASE_ACTION)).fetchone()
    if not row:
        return False
    message = ctx.conn.execute("""SELECT run_id,action_json FROM p0_operator_messages WHERE message_id=?""", (mid,)).fetchone()
    if not message:
        return False
    run = authorized(ctx, message["run_id"])
    action = json.loads(message["action_json"])
    plan = _displayed_plan(ctx.conn, run["run_id"], mid, action.get("preview_id"), action.get("preview_sha256"))
    if not plan or plan["budget_ref"] != row["subject_id"]:
        return False
    if plan.get("budget_scope") == "workspace":
        submitted = ctx.conn.execute("""SELECT count(*) FROM events WHERE kind='p0.operator.submitted'
              AND run_id=? AND subject_id IN (?,?)""", (run["run_id"], action["preview_id"], mid)).fetchone()[0]
        if submitted != 2:
            return False
        child = plan.get("run_allotment", {})
        current, _ = _funding_plan(ctx.conn, run, "workspace", plan["resource"], plan["new_limit"], child.get("new_limit"))
        if current != plan:
            return False
    elif row["run_id"] != run["run_id"]:
        return False
    subject = budgets.increase_subject(plan["budget_ref"], plan["resource"], plan["new_limit"])
    return subject.kind == row["subject_kind"] and subject.sha256 == row["subject_sha256"]


def perform(ctx, run, mid, action):
    if action["kind"] == "budget_preview":
        return _preview(ctx, run, mid, action)
    conn, rid = ctx.conn, run["run_id"]
    preview_id, digest = action["preview_id"], action["preview_sha256"]
    formal = conn.execute("SELECT preview_json FROM p0_intent_changes WHERE run_id=? AND change_id=?",
                          (rid, preview_id)).fetchone()
    if formal:
        if action["kind"] == "budget_decline":
            raise SchemaInvalid("Budget decline applies to funding allocation previews")
        if not all(d["item_type"] == "resource_limit" for d in json.loads(formal[0])):
            raise SchemaInvalid("The indicated change also edits non-budget Intent. Use its exact confirm action.")
        confirm = {"kind": "confirm", "change_id": preview_id, "preview_sha256": digest}
        if "acknowledge_consequences" in action:
            confirm["acknowledge_consequences"] = action["acknowledge_consequences"]
        return intent._apply_local(conn, rid, mid, confirm)
    plan = _displayed_plan(conn, rid, mid, preview_id, digest, action["kind"])
    if not plan:
        raise PermissionDenied("Confirm this run's displayed pending budget preview in a later local action")
    scope = plan.get("budget_scope", "run")
    if action["kind"] == "budget_decline":
        store.append_event(conn, kind="p0.operator.budget_declined", run_id=rid, subject_kind="operator_input",
                           subject_id=preview_id, actor=ctx.actor,
                           payload={"message_id": mid, "preview_sha256": digest, "budget_scope": scope})
        return {"status": "declined", "budget_scope": scope, "preview_id": preview_id, "preview_sha256": digest}
    key, target = plan["resource"], plan["new_limit"]
    child = plan.get("run_allotment")
    current, _ = _funding_plan(conn, run, scope, key, target, child["new_limit"] if child else None)
    if current != plan:
        raise StaleRevision("The allocation changed after display. Request a fresh budget preview.")
    if scope == "workspace":
        _workspace_capacity(conn, run, plan)
    budget_ref = plan["budget_ref"]
    approval_id = None
    if plan["parent_budget_ref"]:
        set_run_limit(conn, rid, budget_ref, key=key, limit=target, actor=ctx.actor)
    elif target > plan["current_limit"]:
        approval = budgets.request_increase(ctx, budget_ref, key=key, limit=target, reason="Local operator budget adjustment")
        approval_id = approval["approval_id"]
        if approval["status"] == approvals.PENDING:
            approvals.decide(ctx, approval_id=approval_id, decision=approvals.GRANTED, note=f"Confirmed local budget preview {preview_id} ({digest}) for Run {rid}",
                             expected_subject_sha256=approval["subject"]["sha256"], operator_budget_message=mid)
        budgets.raise_limit(conn, budget_ref, key=key, limit=target, approval_id=approval_id, actor=ctx.actor)
    elif target < plan["current_limit"]:
        budgets.tighten(conn, budget_ref, limits={key: target}, actor=ctx.actor, reason="Confirmed local budget preview")
    if child and child["new_limit"] != child["current_limit"]:
        set_run_limit(conn, rid, child["budget_ref"], key=key, limit=child["new_limit"], actor=ctx.actor)
    funding = {}
    if scope == "workspace":
        funding = {"workspace_id": plan["workspace_id"], "workspace_budget_ref": budget_ref,
                   "run_budget_ref": plan["selected_run_budget_ref"]}
        if child:
            funding["run_limit"] = child["new_limit"]
    store.bump_revision(conn, rid)
    store.append_event(conn, kind="p0.operator.budget_applied", run_id=rid, subject_kind="operator_input",
                       subject_id=preview_id, actor=ctx.actor, payload={"message_id": mid, "preview_sha256": digest,
                       "approval_id": approval_id, "resource": key, "limit": target, **funding})
    return {"status": "committed", "budget_scope": scope, "preview_id": preview_id, "preview_sha256": digest,
            "approval_id": approval_id, "resource": key, "limit": target, **funding}
