import json
from types import SimpleNamespace
import unittest

from gx_core import budgets
from gx_core.errors import ScopeDenied
from .test_wave2_brain_autonomy import _open_wave25_study


class HostRetry(unittest.TestCase):
    def test_timed_out_wait_joins_live_commission_and_preserves_independent_review(self):
        s = _open_wave25_study(self)
        a, ref = s.lead, s.materials[0]
        def emit(kind, item):
            s.roots._observe(SimpleNamespace(message={"method":kind, "params":{
                "threadId":a.thread, "turnId":a.turn, "item":item}}))
        def raw(item):
            emit("rawResponseItem/completed", item)
        raw(dict(type="function_call", namespace="collaboration", name="spawn_agent", call_id="spawn-8",
                 arguments=json.dumps(dict(task_name="table_units",message="Check calibration units. Use "+ref))))
        emit("item/completed",dict(type="subAgentActivity", kind="started", id="a8",
                                   agentPath="/root/table_units", agentThreadId="child-a8"))
        raw(dict(type="function_call", namespace="collaboration", name="wait_agent", call_id="wait-8",arguments="{}"))
        raw(dict(type="function_call_output",call_id="wait-8",output=json.dumps({"message":"Wait timed out.","timed_out":True})))
        args = dict(expected_output="Cited answer", input_refs=[ref], consultation_kind="consultation")
        account = budgets.budget_for(s.conn,run_id=s.run_id)
        initial = dict(budgets.state(s.conn,account)["reserved"])
        for question in ("Reconcile calibration units across measurements.", "Continue table_units against the original."):
            with self.assertRaises(ScopeDenied) as caught:
                s.call(a, "gx_open_module", dict(args, question=question), question)
            child, = caught.exception.details["active_native_children"]
            self.assertEqual((child["child_id"], child["spawn_call_id"], child["wait_call_id"]), ("child-a8","spawn-8","wait-8"))
        self.assertEqual(initial, dict(budgets.state(s.conn,account)["reserved"]))
        for question, extra in (("Check duplicate batch identifiers.",{}),
                                ("Reconcile calibration units across measurements.",{"communication":"isolated"})):
            self.assertIn("module_instance_id",s.call(a, "gx_open_module", dict(args,question=question,**extra),str(extra)))

    def test_v1_targeted_timeout_and_shared_output_instructions(self):
        from gx_core.p0 import v62_modules

        study = _open_wave25_study(self)
        actor, ref = study.lead, study.materials[0]
        def emit(method, item):
            study.roots._observe(SimpleNamespace(message={"method": method, "params": {
                "threadId": actor.thread, "turnId": actor.turn, "item": item}}))
        def matches(question):
            return v62_modules.check_existing_delegation_status(
                study.conn, study.run_id, parent_thread_id=actor.thread, question=question,
                input_refs=[ref])["active_native_children"]

        child_a = "0198ec2e-5260-7520-9cd8-cfb0b474275e"
        child_b = "0198ec2e-5260-7520-9cd8-cfb0b474275f"
        for child, question in ((child_a, "Check calibration units."), (child_b, "Check column labels.")):
            emit("item/completed", dict(type="collabAgentToolCall", tool="spawnAgent", status="completed",
                 id="spawn-" + child, senderThreadId=actor.thread, receiverThreadIds=[child],
                 prompt=f"{question} Return a cited answer. Read {ref}"))
        def timed_out(namespace, call_id, settings, result):
            emit("rawResponseItem/completed", dict(type="function_call", namespace=namespace, name="wait_agent",
                 call_id=call_id, arguments=json.dumps(settings)))
            emit("rawResponseItem/completed", dict(type="function_call_output", call_id=call_id,
                 output=json.dumps(dict(result, timed_out=True))))

        timed_out("multi_agent_v1", "wait-one", {"targets": [child_a]}, {"status": {}})
        self.assertEqual(matches("Check calibration units.")[0].get("wait_call_id"), "wait-one")
        self.assertNotIn("wait_call_id", matches("Check column labels.")[0])
        timed_out("multi_agent_v1", "wait-both", {"targets": [child_a, child_b]}, {"status": {}})
        for question in ("Check calibration units.", "Check column labels."):
            self.assertEqual(matches(question)[0].get("wait_call_id"), "wait-both")

        # V2 rejects targets. A mismatched raw result is not timeout evidence.
        timed_out("collaboration", "wait-mailbox", {"targets": [child_a]}, {"message": "Wait timed out."})
        self.assertEqual(matches("Check calibration units.")[0].get("wait_call_id"), "wait-both")
        timed_out("collaboration", "wait-all", {}, {"message": "Wait timed out."})
        self.assertEqual(matches("Check column labels.")[0].get("wait_call_id"), "wait-both")
        for question in ("Check duplicate batch identifiers and return a cited answer.",
                         "Count rows missing batch identifiers in the report from " + child_a + "."):
            self.assertEqual(matches(question), [])
        args = dict(question="Check batch identifiers and return a cited answer.", expected_output="Cited answer",
                    input_refs=[ref], consultation_kind="consultation")
        self.assertIn("module_instance_id", study.call(actor, "gx_open_module", args, "independent-review"))

    def test_v2_failed_same_name_spawn_does_not_inherit_successful_child(self):
        study = _open_wave25_study(self)
        actor, ref = study.lead, study.materials[0]
        def emit(method, item):
            study.roots._observe(SimpleNamespace(message={"method": method, "params": {
                "threadId": actor.thread, "turnId": actor.turn, "item": item}}))
        def spawn(call_id, question):
            emit("rawResponseItem/completed", dict(type="function_call", name="spawn_agent", namespace="collaboration",
                 call_id=call_id, arguments=json.dumps({"task_name": "reader", "message": question + " Read " + ref})))
        spawn("first", "Check sample labels.")
        emit("item/completed", dict(type="subAgentActivity", id="first", kind="started",
                                    agentPath="/root/reader", agentThreadId="child-one"))
        spawn("collision", "Count missing source rows.")
        emit("rawResponseItem/completed", dict(type="function_call_output", call_id="collision",
                                              output="agent task name already exists"))
        args = dict(expected_output="Cited answer", input_refs=[ref], consultation_kind="consultation")
        with self.assertRaises(ScopeDenied) as caught:
            study.call(actor, "gx_open_module", dict(args, question="Check sample labels."), "prior")
        child, = caught.exception.details["active_native_children"]
        self.assertEqual((child["child_id"], child["spawn_call_id"]), ("child-one", "first"))
        reply = study.call(actor, "gx_open_module", dict(args, question="Count missing source rows."), "new-review")
        self.assertIn("module_instance_id", reply)
