"""Offline native commissions, settlement and replay on synthetic clock records."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import draft
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.p0 import harness_policy, v62_budget, v62_catalog, v62_modules, v62_reports, v62_rounds
from gx_core.persistence import store


class ResearchRounds(unittest.TestCase):
    def study(self, effort="deep", **policy):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        spec = dict(research_effort=effort, research_modules=["ad_hoc@1"],
                    capabilities=["fixture-grid@1"], module_policy=policy)
        self.s = self.enterContext(ResearchStudy(directory / "work", spec_updates=spec))
        self.source = self.s.materials[0]
        return self.s

    def args(self, key, **options):
        return dict(question=f"Clock {key} metadata?", expected_output="Report the time zone.",
                    input_refs=[self.source], operation_key=key, **options)

    def open(self, who, arguments, tag):
        return self.s.call(who, "gx_open_module", arguments, tag)

    def handover(self, actor, key):
        self.s.call(actor, "gx_decide_revision", {"decision": draft()}, "idle-" + key)

    def deliver(self, opened, key, *, adverse=False):
        worker = self.s.bind(opened["task_id"])
        self.s.call(worker, "gx_read_artifact", {"ref": self.source}, "read-" + key)
        finding = dict(text="Time zone missing.", source_refs=[self.source])
        if adverse:
            finding["kind"] = "counterevidence"
        return self.s.report(worker, self.source, key="send-" + key, findings=[finding])

    def history(self):
        return v62_rounds._history(self.s.conn, self.s.run_id)

    def stage(self, key, **options):
        args = self.args(key, round=1, sub_budget=dict(api_calls=12, tokens=12000, worker_tasks=12), **options)
        return self.s.bind(self.open(self.s.lead, args, key)["task_id"])

    def consultation(self, kind="consultation"):
        return dict(module_id="ad_hoc", module_version="1", round=1, focus="Clock label",
                    expected_delivery="Check the time zone.", capabilities=[], operation_key="lookup",
                    input_refs=[self.source], consultation_kind=kind,
                    sub_budget=dict(api_calls=2, tokens=2000, worker_tasks=2))

    def assert_key_conflict(self, error, prior):
        self.assertRegex(error.message.lower(), r"(new|different|fresh|another) (operation[_ ]?)?key")
        body = json.dumps(error.to_payload())
        for field in ("parent_scope", "parent_module_instance_id", "parent_task_id", "module_instance_id",
                      "budget_ref", "request_sha256"):
            self.assertNotIn(field, body)
            if prior.get(field) and prior[field] != "run":
                self.assertNotIn(prior[field], body)

    def test_complete_consultation_replay_and_frozen_parent_isolation(self):
        for mode in ("quick", "lead", "shared", "inherited", "explicit"):
            with self.subTest(mode=mode):
                s = self.study("quick" if mode == "quick" else "deep")
                parent = s.lead if mode in ("quick", "lead") else self.stage(
                    "stage", **({"communication": "isolated"} if mode == "inherited" else {}))
                args = self.consultation("critical_dependency" if mode == "inherited" else "consultation")
                if mode == "explicit":
                    args["communication"] = "isolated"
                budget = args["sub_budget"]
                zeros = dict(args, sub_budget=dict(budget, gpu_jobs=0, gpu_minutes=0))
                initial = self.open(parent, zeros if mode == "shared" else args, "start")
                self.assertEqual(self.open(parent, args, "implicit"), initial)
                self.assertEqual(self.open(parent, zeros, "zeros"), initial)
                self.assertEqual(self.open(parent, dict(args, sub_budget=dict(budget, gpu_minutes=0.0)),
                                           "decimal"), initial)
                if mode == "inherited":
                    self.assertEqual(self.open(parent, dict(zeros, communication="isolated"), "canonical"), initial)
                if mode == "explicit":
                    with self.assertRaises(IdempotencyConflict):
                        self.open(parent, {k: v for k, v in args.items() if k != "communication"}, "omitted")
                for i, change in enumerate((dict(focus="Other labels"), dict(round=2), dict(communication="shared"),
                                            dict(sub_budget=dict(budget, gpu_minutes=1)),
                                            dict(sub_budget=dict(budget, tokens=1001)))):
                    with self.assertRaises(IdempotencyConflict):
                        self.open(parent, dict(args, **change), f"changed-{i}")
                for invalid in (-1, False):
                    with self.assertRaises(SchemaInvalid):
                        self.open(parent, dict(args, sub_budget=dict(budget, gpu_jobs=invalid)), f"bad-{invalid}")
                self.deliver(initial, mode)
                if parent is not s.lead:
                    s.call(parent, "gx_read_artifact", {"ref": self.source}, "read-stage")
                    s.report(parent, self.source, key="report-stage", text="Time zone not stated.")
                    self.assertEqual(s.rows("SELECT status FROM tasks WHERE task_id=?", parent.task_id)[0]["status"],
                                     "ACCEPTED")
                self.assertEqual(self.open(parent, args, "late"), initial)
                self.assertEqual(len(s.rows("SELECT 1 FROM v62_modules")), 1 if parent is s.lead else 2)

    def test_sibling_and_run_cannot_take_child_receipts(self):
        s = self.study(max_parallel=5)
        parent, peer = self.stage("one", communication="isolated"), self.stage("two")
        full = self.consultation()
        full.update(communication="isolated")
        full["sub_budget"].update(gpu_jobs=0, gpu_minutes=0)
        for style, args in (("minimal", self.args("simple")), ("full", full)):
            first = self.open(parent, args, style)
            for name, outsider in (("peer", peer), ("run", s.lead)):
                with self.assertRaises(IdempotencyConflict) as caught:
                    self.open(outsider, args, f"{style}-{name}")
                self.assert_key_conflict(caught.exception, first)
            self.assertEqual(self.open(parent, args, "retry-" + style), first)
        self.assertEqual(len(s.rows("SELECT 1 FROM v62_modules")), 4)

    def test_recheck_owner_between_prepare_and_admission(self):
        s = self.study(max_parallel=5)
        first, other = self.stage("one"), self.stage("two")
        request = self.args("race")
        prepare = v62_modules.prepare_open
        accepted = []

        def pause(*a, **kw):
            plan = prepare(*a, **kw)
            with patch.object(v62_modules, "prepare_open", prepare):
                accepted.append(self.open(other, request, "winner"))
            return plan

        with patch.object(v62_modules, "prepare_open", pause), \
                patch.object(v62_budget, "open_child", wraps=v62_budget.open_child) as reserve:
            with self.assertRaises(IdempotencyConflict) as caught:
                self.open(first, request, "loser")
            self.assert_key_conflict(caught.exception, accepted[0])
            self.assertEqual(reserve.call_count, 1)
        self.assertEqual(self.open(other, request, "winner-retry"), accepted[0])
        self.assertEqual(len(s.rows("SELECT 1 FROM v62_modules")), 3)

    def test_policy_only_for_new_medium_and_deep_research(self):
        spec = dict(harness_policy=harness_policy.VERSION, research_effort="deep")
        for change in ({"research_effort": "quick"}, {"historical_replay": True},
                       {"harness_policy": harness_policy.LEGACY_VERSION}, {"harness_policy": None}):
            self.assertNotIn("round_policy", v62_catalog._policy({**spec, **change}))
        self.assertTrue(v62_rounds._formal_member({}))
        self.assertTrue(v62_rounds._formal_member({"module_role": "unknown", "consultation_kind": "consultation"}))
        for flag in ("diagnostic_readonly", "closeout_audit"):
            self.assertFalse(v62_rounds._formal_member({flag: True}))

    def test_replay_before_seal_checks_and_default_advances(self):
        for effort, full in [("deep", False), ("medium", True)]:
            with self.subTest(effort=effort):
                s = self.study(effort)
                self.assertEqual(v62_catalog.policy(s.conn, s.run_id)["round_policy"], v62_rounds.FORMAL_ROUNDS)
                args = self.args("first")
                if full:
                    args = dict(module_id="ad_hoc", module_version="1", operation_key="first",
                                focus=args["question"], expected_delivery=args["expected_output"],
                                input_refs=[self.source], capabilities=[],
                                sub_budget={"api_calls": 3, "tokens": 3000, "worker_tasks": 3})
                    with self.assertRaises(SchemaInvalid):
                        self.open(s.lead, args, "missing-round")
                    args["round"] = 1
                first = self.open(s.lead, args, "first")
                self.handover(s.lead, "first")
                one = self.deliver(first, "first")
                lead = s.next_actor("run")
                self.assertEqual([r["round"] for r in self.history()], [1])
                self.assertEqual(self.open(lead, args, "resume"), first)
                # A parent cannot normally be OPEN after sealing. Exercise this guard independently
                # on the actual sealed row, without changing its contents or forging an active lease.
                critical = {"module_role": "consultation_worker", "consultation_kind": "critical_dependency"}
                policy = v62_catalog.policy(s.conn, s.run_id)
                with self.assertRaises(StaleRevision):
                    v62_rounds.require_open_round(s.conn, s.run_id, policy, 1, first, critical)
                with self.assertRaises(ScopeDenied):
                    v62_rounds.require_open_round(s.conn, s.run_id, dict(policy, explicit_round_limit=True,
                                                  max_rounds=1), 2, {"round": 2}, critical)
                with self.assertRaises(IdempotencyConflict):
                    self.open(lead, dict(args, round=2), "altered")
                with self.assertRaises(StaleRevision):
                    self.open(lead, self.args("duplicate", round=1), "duplicate")
                second = self.open(lead, self.args("next"), "next")
                self.assertEqual(second["round"], 2)
                self.handover(lead, "next")
                two = self.deliver(second, "next")
                s.next_actor("run")
                history = self.history()
                self.assertEqual([r["round"] for r in history], [1, 2])
                self.assertEqual([r["outcomes"][0]["report_ref"] for r in history],
                                 [one["report_ref"], two["report_ref"]])
                self.assertEqual(history[-1]["consecutive_no_progress"], 2)

    def test_commit_race_both_orders_retry_without_reserving(self):
        for seal_first in (True, False):
            with self.subTest(seal_first=seal_first):
                s = self.study()
                first = self.open(s.lead, self.args("old"), "old")
                self.handover(s.lead, "old")
                settle = v62_rounds.reconcile
                with patch.object(v62_rounds, "reconcile", return_value=None):
                    one = self.deliver(first, "old")
                    lead = s.next_actor("run")
                self.assertFalse(self.history())
                args = self.args("new")
                if seal_first:
                    prepare = v62_modules.prepare_open

                    def pause(*a, **kw):
                        plan = prepare(*a, **kw)
                        self.assertEqual(plan.payload["round"], 1)
                        settle(s.conn, s.run_id)
                        return plan

                    with patch.object(v62_modules, "prepare_open", pause), \
                            patch.object(v62_budget, "open_child", wraps=v62_budget.open_child) as reserve:
                        with self.assertRaises(StaleRevision):
                            self.open(lead, args, "raced")
                        reserve.assert_not_called()
                    self.assertEqual(len(s.rows("SELECT 1 FROM v62_modules")), 1)
                    second = self.open(lead, args, "retry")
                    self.assertEqual(second["round"], 2)
                else:
                    transaction = store.transaction
                    opened = []

                    def insert_before_seal(*a, **kw):
                        if kw.get("transaction_owner") == v62_rounds.OWNER and kw.get("operation") == "settle":
                            opened.append(self.open(lead, args, "overlap"))
                        return transaction(*a, **kw)

                    with patch.object(store, "transaction", insert_before_seal):
                        settle(s.conn, s.run_id)
                    self.assertFalse(self.history())
                    second, = opened
                    self.assertEqual(second["round"], 1)
                self.handover(lead, "new")
                two = self.deliver(second, "new")
                s.next_actor("run")
                outcomes = [item["report_ref"] for r in self.history() for item in r["outcomes"]]
                self.assertCountEqual(outcomes, [one["report_ref"], two["report_ref"]])

    def test_background_does_not_consume_cap_or_hide_late_counterevidence(self):
        s = self.study(max_rounds=1)
        brief = self.open(s.lead, self.args("quick", round=99, consultation_kind="consultation"), "quick")
        self.handover(s.lead, "quick")
        v62_rounds.reconcile(s.conn, s.run_id)
        self.assertFalse(self.history())
        report = self.deliver(brief, "quick", adverse=True)
        lead = s.next_actor("run")
        self.assertTrue(report["wake_event_id"])
        self.assertIn(report["report_ref"], json.dumps(s.brief(lead)))
        self.assertIn(report["report_ref"], json.dumps(v62_reports.substantive_counterevidence(s.conn, s.run_id)))
        self.assertFalse(self.history())
        stage = self.open(lead, self.args("formal"), "formal")
        self.assertEqual(stage["round"], 1)
        self.handover(lead, "formal")
        self.deliver(stage, "formal")
        lead = s.next_actor("run")
        with self.assertRaises(ScopeDenied):
            self.open(lead, self.args("over"), "over")
        self.open(lead, self.args("short", consultation_kind="consultation"), "short")

    def test_assignment_and_membership_use_frozen_roles_without_per_member_queries(self):
        s = self.study()
        for name in ("source", "clock", "reference"):
            self.open(s.lead, self.args(name, round=99, consultation_kind="consultation"), name)
        statements = []
        s.conn.set_trace_callback(statements.append)
        try:
            self.assertEqual(v62_rounds.opening_number(s.conn, s.run_id), 1)
            self.assertEqual(v62_rounds.opening_number(s.conn, s.run_id, recipe=True), 1)
            self.assertFalse(v62_rounds._members(s.conn, s.run_id))
        finally:
            s.conn.set_trace_callback(None)
        self.assertFalse(any("p0_module_hierarchy" in sql for sql in statements))

    def test_nested_inherits_and_critical_waits(self):
        s = self.study(max_rounds=2)
        stage = self.open(s.lead, self.args("stage", round=2), "stage")
        worker = s.bind(stage["task_id"])
        for kind in ("consultation", "critical_dependency"):
            with self.assertRaises(ScopeDenied):
                self.open(worker, self.args(kind, round=1, consultation_kind=kind), "conflict-" + kind)
            child = self.open(worker, self.args(kind, consultation_kind=kind), kind)
            self.assertEqual(child["round"], 2)
            critical = kind == "critical_dependency"
            mid = child["module_instance_id"]
            self.assertEqual(mid in {m["module_instance_id"] for m in v62_rounds._members(s.conn, s.run_id)[2]},
                             critical)
            self.assertEqual(mid in {m.get("module_instance_id") for m in v62_rounds._waiting(s.conn, s.run_id)},
                             critical)

    def test_append_to_unsealed_prior_round_and_ignore_late_lookup_cursor(self):
        s = self.study()
        budget = {"api_calls": 3, "tokens": 3000, "worker_tasks": 3}
        calls = [self.open(s.lead, self.args(key, round=n, sub_budget=budget, **opts), key)
                 for key, n, opts in [("a", 1, {}), ("b", 2, {}), ("c", 1, {}),
                                      ("lookup", 1, {"consultation_kind": "consultation"})]]
        self.handover(s.lead, "all")
        reports = [self.deliver(calls[i], str(i)) for i in (2, 0, 1, 3)]
        s.next_actor("run")
        first, second = self.history()
        self.assertEqual([first["round"], second["round"]], [1, 2])
        self.assertEqual(first["through_cursor"], reports[1]["wake_event_id"])
        self.assertCountEqual([m["report_ref"] for m in first["outcomes"]],
                              [r["report_ref"] for r in reports[:2]])
        self.assertEqual([m["report_ref"] for m in second["outcomes"]], [reports[2]["report_ref"]])

    def test_recipe_uses_next_formal_round_in_current_goal_after_cold_reopen(self):
        from acceptance.harness_refactor.macro.test_macro_recipe import NativeMacro
        from acceptance.v621.test_goal_versions import GoalVersions
        from acceptance.v62a.interleavings_fixture import Scenario

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = NativeMacro()
        rid = fixture._start(work, "original", "Clock record. Time zone unavailable.")
        with Scenario(work, reopen=True) as a:
            fixture._bind(a, rid)
            source = a.materials[0]
            args = dict(module_id="ad_hoc", module_version="1", focus="Check timing metadata.",
                        expected_delivery="State the time zone.", operation_key="clock", round=4, input_refs=[source],
                        capabilities=["artifact-analysis@1"], method_choices=[],
                        tools=["gx_decide_revision", "gx_read_artifact", "gx_submit_module_report"],
                        sub_budget={"api_calls": 2, "tokens": 2000, "worker_tasks": 2})
            opened = a.call(a.lead, "gx_open_module", args, "open")
            mid = opened["module_instance_id"]
            gate = {"key": "read", "question": "Which time zone?", "mode": "all",
                    "ports": [{"slot": "clock", "alternatives": [{"module_instance_id": mid, "output_name": "report"}]}]}
            a.call(a.lead, "gx_watch_join", gate, "watch")
            a.call(a.lead, "gx_decide_revision", {"decision": draft()}, "handover")
            worker = a.bind(opened["task_id"])
            a.call(worker, "gx_read_artifact", {"ref": source}, "read")
            a.report(worker, source, "report", text="The time zone is not specified.")
            lead = a.next_actor("run")
            save = dict(recipe_id="clock-check", version="1", title="Check clock chronology", nodes=[],
                        inputs=[dict(name="log", artifact_ref=source)], id_alignment="clock", units="s",
                        missing_values="unresolved", macro=dict(join_key="read", modules=[dict(
                            slot="clock", module_instance_id=mid, question="Which time zone is specified?",
                            expected_delivery="Time zone metadata.")]))
            saved = a.call(lead, "gx_save_recipe", save, "save")
            replay = dict(recipe=saved["reference"], digest=saved["digest"], prefix="timing",
                          branch="local:timing", inputs={"log": source})
            old = v62_rounds._history(a.conn, rid)
            self.assertEqual([r["round"] for r in old], [4])
            a.roots._observe(SimpleNamespace(message={"method": "turn/completed", "params": {
                "threadId": worker.thread, "turn": {"id": worker.turn, "status": "completed"}}}))
            GoalVersions().change_goal(a)
        with Scenario(work, reopen=True) as b:
            fixture._bind(b, rid)
            with self.assertRaises(IdempotencyConflict) as caught:
                b.call(b.lead, "gx_open_module", args, "old-key-new-goal")
            self.assert_key_conflict(caught.exception, opened)
            self.assertEqual(v62_rounds._history(b.conn, rid, goal_version=1), old)
            self.assertEqual(v62_rounds._history(b.conn, rid), [])
            first, = b.call(b.lead, "gx_instantiate_recipe", replay, "cold")["module_calls"]
            self.assertEqual(first["arguments"]["round"], 1)
            b.call(b.lead, "gx_open_module", dict(args, operation_key="another", round=1), "another")
            later, = b.call(b.lead, "gx_instantiate_recipe", replay, "concurrent")["module_calls"]
            self.assertEqual(later["arguments"]["round"], 2)
            self.assertEqual(first["arguments"]["operation_key"], later["arguments"]["operation_key"])
