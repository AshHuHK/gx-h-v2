"""A short native close records the same evidence-grounded Run decision as the full tool."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch, draft
from gx_core.domain import ids
from gx_core.errors import ScopeDenied
from gx_core.hostobs.app_server_client import NO_TOOL_RESPONSE, ReceivedMessage
from gx_core.p0 import v6_goal, v6_native


CLOSE = "gx_close_run"
CONCLUSION = "The archive index contains observation A17."


def terminal_menu(study, actor):
    row = study.roots._binding(actor.thread)
    tools = study.roots._settings(row, new=True)["dynamicTools"]
    namespace = next(t for t in tools if t.get("type") == "namespace" and t["name"] == "gx")
    return {tool["name"]: tool for tool in namespace["tools"]}


class RunClose(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def study(self, *, reopen=False, **options):
        return ResearchStudy(self.work, reopen=reopen, spec_updates={
            "capabilities": [], "plugins": [], "research_effort": "medium", **options})

    def test_compact_native_close_records_evidence_and_replays_one_terminal_decision(self):
        with self.study() as s:
            lead = s.lead
            menu = terminal_menu(s, lead)
            self.assertIn(CLOSE, sorted(menu))
            shape = menu[CLOSE]["inputSchema"]
            self.assertEqual(set(shape["required"]), {"conclusion", "evidence_refs"})
            self.assertEqual(shape["properties"]["conclusion"]["type"], "string")
            for key in ("evidence_refs", "claim_refs", "unresolved"):
                self.assertEqual(shape["properties"][key]["items"]["type"], "string")
            # The bundled host compacts dynamic schemas above 5,000 UTF-8 bytes.
            self.assertLess(len(ids.canonical_json(shape).encode()), 5000)
            ref, = s.materials
            s.call(lead, "gx_read_artifact", {"ref": ref}, "read-index")
            args = {"conclusion": CONCLUSION, "evidence_refs": [ref]}
            request = {"namespace": "gx", "tool": CLOSE, "arguments": args, "threadId": lead.thread,
                       "turnId": lead.turn, "callId": "close-index"}
            wire = ReceivedMessage(1, {"method": "item/tool/call", "params": request})
            self.assertIs(s.roots._callback(wire), NO_TOOL_RESPONSE)
            s.advance()
            s.roots.active_turns.clear()
            receipt = s.roots._call(request)
            self.assertEqual(receipt["task_status"], "ACCEPTED")
            saved, = s.rows("SELECT request_json FROM v6_decisions")
            decision = json.loads(saved["request_json"])["decision"]
            self.assertEqual(decision["evidence_refs"], [ref])
            self.assertEqual(decision["rationale"], CONCLUSION)
            self.assertEqual(decision["ops"], [{"op": "close_run", "reason": CONCLUSION,
                                                "claim_refs": [], "unresolved": []}])
            raw, = s.rows("SELECT request_json FROM p0_v6_native_calls WHERE call_id=?", request["callId"])
            self.assertEqual(json.loads(raw["request_json"]), request)
            self.assertEqual(s.rows("SELECT status, stop_decision_ref FROM v6_goals"),
                             [{"status": "CLOSED", "stop_decision_ref": receipt["decision_ref"]}])
            with self.assertRaises(ScopeDenied):
                s.roots._call({**request, "arguments": {**args, "conclusion": "The index was empty."}})

    def test_incomplete_close_returns_the_original_reminder_before_adopting_cited_claim(self):
        with self.study(closing_terms={"core_materials": [{"role": "material", "question": "goal"}]}) as s:
            lead, (ref,) = s.lead, s.materials
            gap = "The index does not contain the original observation."
            args = {"conclusion": gap, "evidence_refs": [], "stop_reason": "INSUFFICIENT_DATA", "unresolved": [gap]}
            request = {"namespace": "gx", "tool": CLOSE, "arguments": args, "threadId": lead.thread,
                       "turnId": lead.turn, "callId": "incomplete"}
            wire = ReceivedMessage(1, {"method": "item/tool/call", "params": request})
            response = s.roots._callback(wire)
            self.assertTrue(response["success"])
            reminder = json.loads(response["contentItems"][0]["text"])
            self.assertEqual(reminder["outcome"], "core_evidence_available")
            self.assertEqual(reminder["materials"][0]["ref"], ref)
            self.assertEqual(s.roots._callback(wire), response)
            self.assertFalse(s.roots.terminal_products.is_terminal(lead.thread, lead.turn))
            s.call(lead, "gx_read_artifact", {"ref": ref}, "review-index")
            claim = s.call(lead, "gx_stage_claim", {"statement": CONCLUSION, "scope": "The supplied index.",
                "criteria": "The entry must be explicitly present.", "limitations": gap, "rationale": CONCLUSION,
                "evidence_refs": [ref], "level": "insufficient"}, "stage-index")["claim_ref"]
            accepted = s.call(lead, CLOSE, {**args, "conclusion": CONCLUSION, "evidence_refs": [ref],
                                            "claim_refs": [claim]}, "close-after-review")
            saved, = s.rows("SELECT request_json FROM v6_decisions WHERE decision_ref=?", accepted["decision_ref"])
            decision = json.loads(saved["request_json"])["decision"]
            self.assertEqual(decision["stop_reason"], args["stop_reason"])
            self.assertEqual(decision["ops"][0]["claim_refs"], [claim])
            self.assertEqual(decision["ops"][0]["unresolved"], [gap])

    def test_unfinished_module_blocks_close_and_has_no_close_grant(self):
        with self.study() as s:
            ref, = s.materials
            grant = s.open_args("read-index", inputs=[ref], caps=[])
            grant.update(module_id="ad_hoc", focus="Inspect the archived observation.",
                         expected_delivery="Report what the archive index records.")
            opened = s.call(s.lead, "gx_open_module", grant, "read-index")
            worker = s.bind(opened["task_id"])
            args = {"conclusion": CONCLUSION, "evidence_refs": [ref]}
            self.assertNotIn(CLOSE, terminal_menu(s, worker))
            self.assertNotIn(CLOSE, {tool["name"] for tool in s.roots.worker_tools})
            with self.assertRaises(ScopeDenied):
                s.call(worker, CLOSE, args, "worker-close")
            with self.assertRaisesRegex(ScopeDenied, "pending module reports"):
                s.call(s.lead, CLOSE, args, "early-close")
            self.assertEqual(s.rows("SELECT status, stop_decision_ref FROM v6_goals"),
                             [{"status": "OPEN", "stop_decision_ref": None}])
            self.assertFalse(s.rows("SELECT decision_ref FROM v6_decisions"))

    def test_delegated_branch_has_no_close_grant(self):
        with self.study() as s:
            opening = branch("archive")
            opening["budget_limits"]["worker_tasks"] = 1
            opened = s.call(s.lead, v6_native.DECIDE, {"decision": draft(opening)}, "open-branch")
            ref, = s.materials
            v6_goal.record_observation(s.conn, s.run_id, ref, source="archive-index")
            lead = s.next_actor("run")
            task = s.call(lead, "gx_delegate_branch", {"branch_id": opened["aliases"]["local:archive"],
                          "question": "Check the archive index."}, "assign-branch")
            owner = s.bind(task["task_id"])
            self.assertNotIn(CLOSE, terminal_menu(s, owner))
            with self.assertRaises(ScopeDenied):
                s.call(owner, CLOSE, {"conclusion": CONCLUSION, "evidence_refs": [ref]}, "branch-close")

    def test_restart_respects_the_native_grant_frozen_before_the_tool_existed(self):
        current_specs = v6_native.tool_specs

        def previous_specs(*args, **kwargs):
            return [tool for tool in current_specs(*args, **kwargs) if tool["name"] != CLOSE]

        with patch.object(v6_native, "tool_specs", previous_specs), self.study() as original:
            lead = original.lead
            self.assertNotIn(CLOSE, terminal_menu(original, lead))
        with self.study(reopen=True) as s:
            s.roots.active_turns[lead.thread] = lead.turn
            self.assertIn(v6_native.DECIDE, terminal_menu(s, lead))
            self.assertNotIn(CLOSE, terminal_menu(s, lead))
            with self.assertRaises(ScopeDenied):
                s.call(lead, CLOSE, {"conclusion": CONCLUSION, "evidence_refs": s.materials}, "old-root")
            self.assertFalse(s.rows("SELECT decision_ref FROM v6_decisions"))
