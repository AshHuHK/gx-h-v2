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
