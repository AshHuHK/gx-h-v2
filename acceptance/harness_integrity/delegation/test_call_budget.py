"""An omitted model-turn allocation can be repaired on the original Lead turn."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from acceptance.harness_refactor.closing.test_closeout import Study
from acceptance.v62a.interleavings_fixture import branch, draft
from gx_core import budgets
from gx_core.artifacts import ArtifactService
from gx_core.hostobs.app_server_client import NO_TOOL_RESPONSE
from gx_core.p0 import metering, v6_native, v62_lead, v62_modules
from gx_core.persistence import store


def callback(study, actor, tool, arguments, call_id):
    params = dict(threadId=actor.thread, turnId=actor.turn, callId=call_id,
                  tool=tool, arguments=arguments)
    response = study.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": params}))
    return response["success"], json.loads(response["contentItems"][0]["text"])


class DelegationCallBudget(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        grid = work / "numbers.json"
        grid.write_text(json.dumps({"synthetic": True, "fixture_version": "1", "method_id": "fixture-grid",
                                    "method_version": "1", "candidates": [{"candidate_id": "two", "x": 2}]}))
        self.study = self.enterContext(Study(work / "study", spec_updates={
            "research_modules": ["ad_hoc@1"], "capabilities": ["fixture-grid@1"],
            "input_files": [{"role": "material", "path": str(grid)}],
        }))
        self.lead = self.study.lead

    def opening(self, key, calls=None):
        s = self.study
        args = s.open_args(key, caps=[], inputs=s.materials)
        args.update(module_id="ad_hoc", focus="Compare the grid readings.",
                    expected_delivery="Report the range and its limitations.",
                    sub_budget={"tokens": 1000, "worker_tasks": 1})
        if calls is not None:
            args["sub_budget"]["api_calls"] = calls
        return args

    def test_omission_repairs_in_same_turn_without_a_partial_or_reservation(self):
        s = self.study
        opening = self.opening("readings")
        ledger = s.rows("SELECT reservation_ref,status,amounts_json FROM budget_reservations ORDER BY rowid")
        deliveries = s.rows("SELECT thread_id,turn_id FROM p0_root_deliveries ORDER BY rowid")
        ok, error = callback(s, self.lead, "gx_open_module", opening, "omit")
        self.assertFalse(ok, "An omitted call budget was accepted as a zero-call module")
        self.assertEqual(error["field"], "sub_budget.api_calls")
        self.assertEqual(error["reason"], "module_call_budget_missing")
        self.assertEqual(error["code"], "SCHEMA_INVALID")
        self.assertIn("sub_budget.api_calls", error["error"])
        self.assertIn("same", error["error"])
        v62_modules.advance(s.conn, s.run_id)
        self.assertEqual(s.rows("SELECT 1 FROM v62_modules"), [])
        self.assertEqual(s.rows("SELECT 1 FROM v62_module_reports"), [])
        self.assertEqual(s.rows("SELECT 1 FROM v62_module_wakes"), [])
        self.assertEqual(ledger, s.rows("SELECT reservation_ref,status,amounts_json FROM budget_reservations ORDER BY rowid"))
        self.assertEqual(deliveries, s.rows("SELECT thread_id,turn_id FROM p0_root_deliveries ORDER BY rowid"))

        opening["sub_budget"]["api_calls"] = 10**6
        ok, denied = callback(s, self.lead, "gx_open_module", opening, "over-budget")
        self.assertFalse(ok)
        self.assertIn("BUDGET_EXCEEDED", denied["error"])
        self.assertEqual(ledger, s.rows("SELECT reservation_ref,status,amounts_json FROM budget_reservations ORDER BY rowid"))
        self.assertEqual(s.rows("SELECT 1 FROM v62_modules"), [])

        opening["sub_budget"]["api_calls"] = 1
        ok, result = callback(s, self.lead, "gx_open_module", opening, "correct")
        self.assertTrue(ok, result)
        self.assertEqual(result["turn_id"], self.lead.turn)
        self.assertEqual(result["operation_key"], "readings")
        self.assertEqual(callback(s, self.lead, "gx_open_module", opening, "redelivery"), (ok, result))
        worker = s.bind(result["task_id"])
        self.assertEqual(len(s.rows("SELECT 1 FROM v62_modules")), 1)
        turn, = s.rows("SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=? AND turn_id=?",
                       worker.thread, worker.turn)
        reservation, = s.rows("SELECT budget_ref,amounts_json,status FROM budget_reservations WHERE reservation_ref=?",
                              turn["reservation_ref"])
        self.assertEqual(reservation["budget_ref"], result["budget_ref"])
        self.assertEqual(json.loads(reservation["amounts_json"])["api_calls"], 1)
        self.assertEqual(reservation["status"], "HELD")
        # One funded turn performed a scoped read, then genuinely ran out of calls.
        self.assertTrue(callback(s, worker, "gx_read_artifact", {"ref": s.materials[0]}, "read")[0])
        s.roots.delivery.observe("turn/completed", {"threadId": worker.thread,
                                                    "turn": {"id": worker.turn, "status": "completed"}})
        with store.transaction(s.conn):
            metering.confirm(s.conn, turn["reservation_ref"], 8)
        for _ in range(2):
            v62_modules.advance(s.conn, s.run_id)
        row, = s.rows("SELECT report_ref FROM v62_module_reports")
        report = ArtifactService(s.conn).read_json(row["report_ref"])
        self.assertEqual((report["author"]["kind"], report["status"]), ("GX", "PARTIAL"))
        self.assertIn("module api_calls allowance exhausted", report["gaps"])
        self.assertEqual(budgets.state(s.conn, result["budget_ref"])["spent"]["api_calls"], 1)

    def test_advertised_allocation_and_explicit_zero_handback(self):
        s = self.study
        brief = s.brief(self.lead)
        _, packet = v62_lead.deliver(s.conn, brief, 4096)
        self.assertTrue(packet["explicit_module_calls"])
        specs = v6_native.tool_specs([], packet, conn=s.conn, run_id=s.run_id)
        tool = next(spec for spec in specs if spec["name"] == "gx_open_module")
        field = tool["inputSchema"]["properties"]["sub_budget"]["properties"]["api_calls"]
        self.assertEqual((field["type"], field["minimum"]), ("integer", 0))
        self.assertIn("zero", field["description"])
        ok, opened = callback(s, self.lead, "gx_open_module", self.opening("handback", calls=0), "accept-zero")
        self.assertTrue(ok, opened)
        for _ in range(2):
            v62_modules.advance(s.conn, s.run_id)
        self.assertEqual(s.rows("SELECT status FROM v62_modules"), [{"status": "PARTIAL"}])
        self.assertEqual(s.rows("SELECT 1 FROM p0_roots WHERE task_id=?", opened["task_id"]), [])
        row, = s.rows("SELECT report_ref FROM v62_module_reports")
        report = ArtifactService(s.conn).read_json(row["report_ref"])
        self.assertEqual((report["status"], report["author"]["kind"]), ("PARTIAL", "GX"))
        self.assertEqual(report["findings"], [])
        self.assertEqual(len(s.rows("SELECT 1 FROM v62_module_wakes")), 1)

    def test_zero_calls_can_run_a_deterministic_job(self):
        s = self.study
        local = branch("local-arithmetic")
        local.update(hypothesis="The score at two is zero.", alternative="The score differs from zero.",
                     method_family="grid enumeration", discriminating_observation="Score at the supplied point.",
                     budget_limits={"api_calls": 0, "job_submissions": 1, "cpu_seconds": 60})
        calc = dict(op="add_node", branch=local["branch"], node="local:score", inputs=s.materials,
                    capability="fixture-grid@1", parameters={"operation": "score"}, depends_on=[],
                    question="What score does the supplied point receive?")
        before = s.rows("SELECT thread_id,turn_id FROM p0_root_deliveries ORDER BY rowid")
        decision = {"decision": draft(local, calc)}
        params = dict(threadId=self.lead.thread, turnId=self.lead.turn, namespace="gx", callId="arithmetic",
                      tool="gx_decide_revision", arguments=decision)
        response = s.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": params}))
        self.assertIs(response, NO_TOOL_RESPONSE)
        receipt = s.call(self.lead, "gx_decide_revision", decision, "arithmetic")
        node = s.settle(receipt["aliases"]["local:score"])
        self.assertEqual(node["status"], "SUCCEEDED")
        raw = ArtifactService(s.conn).read_json(node["result_ref"])
        self.assertEqual(raw["observations"], [{"candidate_id": "two", "x": 2, "score": 0}])
        self.assertEqual(before, s.rows("SELECT thread_id,turn_id FROM p0_root_deliveries ORDER BY rowid"))
        self.assertEqual(len(s.rows("SELECT 1 FROM jobs")), 1)
