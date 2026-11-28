"""Exercise two-level funding through the normal local operator, using an instrument recording."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import unittest

from acceptance.harness_integrity.goal import test_count_progress as sensors
from gx_core import budgets
from gx_core.context import Principal
from gx_core.errors import BudgetExceeded, PermissionDenied
from gx_core.p0 import cli as p0_cli, coordinator, intent, meter_limits, metering, operator, operator_budget


class WorkspaceFunding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sensors.CountProgress.setUpClass()
        cls.addClassCleanup(sensors.CountProgress.doClassCleanups)

    def setUp(self):
        fix = sensors.CountProgress()
        self.addCleanup(fix.doCleanups)
        fix.setUp()
        s = self.study = fix.start(2)
        self.conn = s.conn
        self.root = self.conn.execute("SELECT budget_ref FROM p0_workspace").fetchone()[0]
        self.child = self.conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
        self.op("pause", "--reason", "Keep the instrument study paused for the funding decision.")

    def cmd(self, *args, run=None):
        s = self.study
        return sensors.cli(s.release, "operator", *args, "--state", s.state, "--run-id", run or s.run_id)

    def op(self, *args, run=None):
        p = self.cmd(*args, run=run)
        self.assertEqual(p.returncode, 0, p.stderr or p.stdout)
        return json.loads(p.stdout)["result"]

    def preview(self, workspace=52000, child=52000, mid="funding-proposal"):
        extra = ("--run-limit", child) if child is not None else ()
        return self.op("budget-preview", "--message-id", mid, "--budget-scope", "workspace",
                       "--resource", "tokens", "--limit", workspace, *extra)

    @staticmethod
    def decision(op, plan, mid):
        return (op, "--preview-id", plan["preview_id"], "--preview-sha256", plan["preview_sha256"],
                "--message-id", mid)

    def snapshot(self):
        return {
            "budgets": [tuple(r) for r in self.conn.execute("SELECT budget_ref,limits_json,reserved_json,spent_json FROM budgets ORDER BY budget_ref")],
            "holds": [tuple(r) for r in self.conn.execute("SELECT reservation_ref,status,amounts_json FROM budget_reservations ORDER BY reservation_ref")],
            "approval_rows": self.conn.execute("SELECT count(*) FROM approvals").fetchone()[0],
            "intent_versions": [tuple(r) for r in self.conn.execute("SELECT item_id,version,value_json FROM p0_intent_versions ORDER BY rowid")],
            "goals": [tuple(r) for r in self.conn.execute("SELECT run_id,goal_version,status FROM v6_goals")],
            "status": self.conn.execute("SELECT status FROM runs WHERE run_id=?", (self.study.run_id,)).fetchone()[0],
            "jobs": [tuple(r) for r in self.conn.execute("SELECT job_id,status FROM jobs ORDER BY job_id")],
            "native": self.conn.execute("SELECT count(*) FROM p0_root_deliveries").fetchone()[0],
            "interrupts": self.conn.execute("SELECT count(*) FROM p0_meter_interrupts").fetchone()[0],
        }

    def test_paused_run_executes_same_work_after_explicit_funding_and_resume(self):
        s = self.study
        self.op("resume")
        s.survey()
        output, job = s.count(0)
        available = budgets.state(self.conn, self.child)["available"]["tokens"]
        budgets.spend(self.conn, budget_ref=self.child, subject_kind="instrument_accounting", subject_id="prior-calls",
                      amounts={"tokens": available}, actor="controlled-host")
        arg = dict(budget_ref=self.child, subject_kind="instrument_accounting", subject_id="next-call",
                   amounts={"tokens": 1}, actor="controlled-host")
        with self.assertRaises(BudgetExceeded):
            budgets.reserve(self.conn, **arg)
        # A local native notification arrives after the grant. The real admission owner
        # counts this exposure in addition to prior settled charges.
        metering.observe(self.conn, s.run_id, s.lead.thread, s.lead.thread, s.lead.turn, 21)
        with self.assertRaises(BudgetExceeded) as hard:
            meter_limits.allowance(self.conn, s.run_id, self.child, {})
        risk = hard.exception.details
        self.assertEqual((risk["reason"], risk["scope"], risk["hard_tokens"]),
                         ("budget_exhausted", self.root, 40000))
        self.assertGreater(risk["observed_plus_settled"], 40000)
        self.op("pause")
        before = self.snapshot()
        original_account = budgets.state(self.conn, self.child)
        plan = self.preview()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((plan["spent"], plan["reserved"], plan["unallocated"]),
                         (original_account["spent"]["tokens"], original_account["reserved"].get("tokens", 0), 0))
        self.assertEqual((plan["observed_plus_settled"], plan["native_available_tokens"]),
                         (risk["observed_plus_settled"], risk["available_tokens"]))
        self.assertEqual((plan["preview"]["workspace_id"], plan["preview"]["budget_ref"],
                          plan["preview"]["run_allotment"]["budget_ref"], plan["preview"]["run_id"]),
                         (self.conn.execute("SELECT workspace_id FROM p0_workspace").fetchone()[0],
                          self.root, self.child, s.run_id))
        applied = self.op(*self.decision("budget-apply", plan, "operator-confirm"))
        after = self.snapshot()
        self.assertEqual((applied["limit"], applied["run_limit"]), (52000, 52000))
        for key in ("intent_versions", "goals", "status", "jobs", "native", "interrupts"):
            self.assertEqual(after[key], before[key], key)
        root = budgets.state(self.conn, self.root)
        child = budgets.state(self.conn, self.child)
        self.assertEqual((root["limits"]["tokens"], root["reserved"]["tokens"], child["limits"]["tokens"],
                          child["spent"]["tokens"]), (52000, 52000, 52000, original_account["spent"]["tokens"]))
        self.assertEqual(child["spent"]["tokens"] + child["reserved"].get("tokens", 0), 40000)
        self.assertEqual((child["spent"], child["reserved"]), (original_account["spent"], original_account["reserved"]))
        self.assertTrue(all(budgets.verify(self.conn, x)["ok"] for x in (self.root, self.child)))
        original = self.conn.execute("""SELECT json_extract(payload_json,'$.limits.tokens') FROM events
             WHERE kind='budget.created' AND subject_id=?""", (self.root,)).fetchone()[0]
        self.assertEqual(original, 40000)
        self.assertEqual(self.op(*self.decision("budget-apply", plan, "operator-confirm")), applied)
        self.assertEqual(self.snapshot(), after)
        authorization = dict(self.conn.execute(
            "SELECT subject_id,status,decided_by,decision_note,request_json FROM approvals WHERE approval_id=?",
            (applied["approval_id"],)).fetchone())
        self.assertEqual((authorization["subject_id"], authorization["status"]), (self.root, "GRANTED"))
        self.assertIn("person:", authorization["decided_by"])
        self.assertIn(plan["preview_sha256"], authorization["decision_note"])
        self.assertIn(s.run_id, authorization["decision_note"])
        self.assertEqual(json.loads(authorization["request_json"])["limit"], 52000)
        self.op("resume", "--reason", "Continue the same instrument analysis.")
        hold = budgets.reserve(self.conn, **arg)
        budgets.settle(self.conn, hold["reservation_ref"], actual={"tokens": 1}, actor="controlled-host")
        s.next_actor("run")
        s.survey(key="warm-reading")
        self.assertIn("decision_ref", s.close())
        self.assertEqual(self.snapshot()["jobs"], [(job, "SUCCEEDED")])
        self.assertEqual(self.conn.execute("SELECT job_id FROM artifacts WHERE artifact_ref=?",
                                          (output["artifact_ref"],)).fetchone()[0], job)
        if dest := os.environ.get("GX_WORKSPACE_FUNDING_TRACE"):
            events = [dict(r) for r in self.conn.execute("""SELECT event_id,kind,subject_id FROM events
                WHERE kind IN ('approval.granted','budget.raised','budget.allotment_changed',
                      'p0.operator.budget_displayed','p0.operator.budget_applied') ORDER BY event_id""")]
            Path(dest).write_text(json.dumps(dict(run_id=s.run_id, original_tokens=original, approved=applied,
                prior_spent_tokens=child["spent"]["tokens"], prior_reserved_tokens=child["reserved"].get("tokens",0),
                new_reservation_tokens=1, hard_stop_before=risk, plan=plan["preview"],
                same_job=job, evidence_ref=output["artifact_ref"], events=events), indent=2)+"\n")

    def test_display_authority_denial_and_wrong_subject_have_no_funding_effect(self):
        unauthorized_before = self.snapshot()
        ctx = operator.local_context(self.conn)
        action = {"kind": "budget_preview", "budget_scope": "workspace", "resource": "tokens",
                  "limit": 52000, "run_limit": 52000}
        for bad in (ctx.child(principal=Principal("reader","worker")),
                    ctx.child(principal=Principal("operator","operator",("other-project",))),
                    ctx.child(transport="native_app_server"), ctx.child(native_call={"operator": True})):
            with self.assertRaises(PermissionDenied):
                operator.submit(bad, self.study.run_id, action)
        earlier = operator.submit(ctx, self.study.run_id, action, "unseen")["result"]
        apply = {"kind":"budget_apply", "preview_id":"unseen","preview_sha256":earlier["preview_sha256"]}
        operator.submit(ctx, self.study.run_id, apply, "queued-before-display", queue_only=True)
        self.op("pending")
        with self.assertRaises(PermissionDenied):
            operator.submit(ctx, self.study.run_id, apply, "queued-before-display")
        fake = {**earlier, "preview_sha256":"f"*64}
        self.assertNotEqual(self.cmd(*self.decision("budget-apply", fake, "wrong-amount-digest")).returncode, 0)
        self.assertEqual(self.snapshot(), unauthorized_before)
        sibling = sensors.cli(self.study.release, "start", "--state", self.study.state, "--run-key", "sibling",
                              "--goal", self.study.objective)
        self.assertEqual(sibling.returncode,0,sibling.stderr)
        coordinator.drain_starts(self.conn, self.study.state)
        member = self.conn.execute("SELECT run_id FROM p0_workspace_runs WHERE run_key='sibling'").fetchone()
        self.assertIsNotNone(member, [dict(r) for r in self.conn.execute(
            "SELECT last_error FROM outbox WHERE topic='p0.workspace.start'")])
        other = member[0]
        self.assertNotEqual(self.cmd(*self.decision("budget-apply", earlier, "wrong-run"),run=other).returncode,0)
        before = self.snapshot()
        declined = self.op(*self.decision("budget-decline", earlier, "decline"))
        self.assertEqual((declined["status"], declined["budget_scope"]), ("declined","workspace"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.op(*self.decision("budget-decline", earlier, "decline")), declined)
        self.assertNotEqual(self.cmd(*self.decision("budget-apply", earlier, "late-apply")).returncode,0)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(operator_budget.pending(self.conn, self.study.run_id))

    def test_existing_pending_approval_needs_the_displayed_matching_operator_decision(self):
        state = self.study.directory / "large-local-allocation"
        spec = self.study.directory / "allocation.json"
        spec.write_text(json.dumps({"budget_profile":"oauth_research", "workspace_budget":{"tokens":40000000},
                                    "run_budget":{"tokens":40000000}, "research_modules":[]}))
        started = sensors.cli(self.study.release, "start", "--state", state, "--run-key", "instrument",
                              "--goal", "Review an archived clock reading.", "--goal-config", spec)
        self.assertEqual(started.returncode,0,started.stderr)
        rid = json.loads(started.stdout)["run_id"]

        def invoke(*arguments):
            proc = sensors.cli(self.study.release,"operator",*arguments,"--state",state,"--run-id",rid)
            self.assertEqual(proc.returncode,0,proc.stderr)
            return json.loads(proc.stdout)["result"]

        invoke("pause")
        with closing(p0_cli.existing_db(state, readonly=False)) as conn:
            ctx = operator.local_context(conn)
            physical = conn.execute("SELECT budget_ref FROM p0_workspace").fetchone()[0]
            child = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?",(rid,)).fetchone()[0]
            requests = [budgets.request_increase(ctx, ref, key="tokens", limit=amount, reason=why)
                        for ref, amount, why in ((physical,52000000,"Pending physical request"),
                                                 (physical,53000000,"Different amount"),
                                                 (child,52000000,"Different subject"))]
            request, other_amount, child_request = [a["approval_id"] for a in requests]
            self.assertTrue(all(a["status"] == "PENDING" for a in requests))
            before = [budgets.state(conn, ref) for ref in (physical,child)]
            plan = invoke("budget-preview","--budget-scope","workspace","--resource","tokens","--limit",52000000,
                          "--run-limit",52000000,"--message-id","large-preview")
            apply = {"kind": "budget_apply", "preview_id": plan["preview_id"], "preview_sha256":plan["preview_sha256"]}
            operator.submit(ctx, rid, apply, "pending-confirmation", queue_only=True)
            self.assertTrue(operator_budget.allows_grant(ctx, request, "pending-confirmation"))
            for wrong in (other_amount,child_request):
                self.assertFalse(operator_budget.allows_grant(ctx, wrong, "pending-confirmation"))
            self.assertEqual([budgets.state(conn, ref) for ref in (physical,child)],before)
            self.assertEqual(conn.execute("SELECT count(*) FROM approvals WHERE status='PENDING'").fetchone()[0],3)
            result = invoke(*self.decision("budget-apply",plan,"pending-confirmation"))
            self.assertEqual(result["approval_id"],request)
            existing = dict(conn.execute("SELECT approval_id,status FROM approvals"))
            self.assertEqual(existing,{request:"GRANTED",other_amount:"PENDING",child_request:"PENDING"})
            self.assertEqual([budgets.state(conn, ref)["limits"]["tokens"] for ref in (physical,child)],
                             [52000000,52000000])
            self.assertEqual(conn.execute("SELECT status FROM runs WHERE run_id=?",(rid,)).fetchone()[0],"PAUSED")
            if dest := os.environ.get("GX_WORKSPACE_FUNDING_TRACE"):
                dest = Path(dest)
                dest.with_name(dest.stem+"-pending.json").write_text(json.dumps({
                    "scope":"synthetic isolated meter, no model request", "run_id":rid, "from_each":40000000,
                    "to_each":52000000, "approval_id_pending_before":request, "approval_id_used_by_normal_apply":result["approval_id"],
                    "all_original_approval_ids_after":existing,"preview":plan["preview"], "receipt":result,
                    "status_after":"PAUSED"}, indent=2)+"\n")

    def test_concurrent_decisions_apply_once_and_workspace_only_preserves_child(self):
        old = budgets.state(self.conn, self.child)
        plan = self.preview(child=None)
        with ThreadPoolExecutor(max_workers=2) as threads:
            response = list(threads.map(lambda mid: self.cmd(*self.decision("budget-apply", plan, mid)), ["first","second"]))
        self.assertEqual(sorted(p.returncode for p in response), [0,1], [p.stderr for p in response])
        self.assertTrue(any("displayed pending" in p.stderr for p in response))
        self.assertEqual(budgets.state(self.conn, self.child), old)
        self.assertEqual(budgets.state(self.conn,self.root)["available"]["tokens"],12000)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM approvals WHERE action_kind='budget_increase'").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind='budget.raised'").fetchone()[0],1)

    def test_overdraw_wrong_scope_stale_and_existing_project_cap(self):
        before = self.snapshot()
        for scope, target, run_limit in (("workspace",52000,52001), ("workspace",40000,40000),
                                        ("workspace",10**16,52000), ("run",52000,52000), ("project",52000,52000)):
            rejected = self.cmd("budget-preview","--budget-scope",scope,"--resource","tokens",
                                "--limit",target,"--run-limit",run_limit)
            self.assertNotEqual(rejected.returncode,0)
            self.assertEqual(self.snapshot(), before)
        stale = self.preview(53000,53000,"higher")
        previous = self.preview(51000,51000,"intermediate")
        self.op(*self.decision("budget-apply",previous,"interior-approval"))
        before = self.snapshot()
        rejected = self.cmd(*self.decision("budget-apply",stale,"out-of-date"))
        self.assertNotEqual(rejected.returncode,0)
        self.assertIn("allocation changed",rejected.stderr)
        self.assertEqual(self.snapshot(),before)
        cap = self.op("budget-preview", "--budget-scope","project","--resource","tokens","--limit",40000)
        ack = cap["required_confirmation"].get("acknowledge_consequences")
        self.op("budget-apply","--preview-id",cap["change_id"],"--preview-sha256",cap["preview_sha256"],
                *(("--acknowledge-consequences", ack) if ack else ()))
        current = self.preview(53000,53000,"fresh")
        self.op(*self.decision("budget-apply",current,"fresh-approval"))
        cap, = intent.active_items(self.conn, self.study.run_id, "resource_limit").values()
        self.assertEqual(cap["value"]["max"],40000)
        lines = list(meter_limits.scopes(self.conn,self.study.run_id,self.child))
        self.assertTrue(any(x["scope"].startswith("intent:") and x["hard_tokens"] == 40000 for x in lines))
        with self.assertRaises(BudgetExceeded):
            budgets.reserve(self.conn, budget_ref=self.child, subject_kind="instrument_accounting",
                            subject_id="project-still-binds", amounts={"tokens":40001},actor="controlled-host")


if __name__ == "__main__":
    unittest.main()
