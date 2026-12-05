import json
import unittest
from types import SimpleNamespace

from gx_core import budgets
from .test_wave2_brain_autonomy import _open_wave25_study


class ConsultationIdentityTests(unittest.TestCase):
    def test_native_and_formal_consultations_have_distinct_business_identities(self):
        study = _open_wave25_study(self)
        a = study.lead
        one, two = study.materials[:2]
        question = "Check sample labels."
        args = dict(question=question, expected_output="Cited answer", input_refs=[one],
                    consultation_kind="consultation")
        def observed(method, item):
            study.roots._observe(SimpleNamespace(message=dict(method=method, params=dict(
                threadId=a.thread, turnId=a.turn, item=item))))
        observed("rawResponseItem/completed", dict(type="function_call", namespace="collaboration",
            name="spawn_agent", call_id="native-spawn-a", arguments=json.dumps(
                dict(task_name="label_check", message=question+" Use "+one))))
        observed("item/completed", dict(type="subAgentActivity", id="response-1", kind="started",
            agentThreadId="native-label-reader", agentPath="/root/label_check"))
        account = budgets.budget_for(study.conn, run_id=study.run_id)
        first = study.call(a, "gx_open_module", args, "open-a")
        funded = dict(budgets.state(study.conn, account)["reserved"])
        replay = study.call(a, "gx_open_module", args, "retry-a")
        self.assertEqual(first["module_instance_id"], replay["module_instance_id"])
        self.assertEqual(dict(budgets.state(study.conn, account)["reserved"]), funded)
        for label, independently in (("question", {"question":"Inspect row units."}), ("material", {"input_refs":[two]})):
            with self.subTest(label=label):
                reply = study.call(a, "gx_open_module", dict(args,**independently), "open-"+label)
                self.assertNotEqual(first["module_instance_id"], reply["module_instance_id"])
                repeated = study.call(a, "gx_open_module", dict(args,**independently), "replay-"+label)
                self.assertEqual(reply["module_instance_id"], repeated["module_instance_id"])
        self.assertEqual(study.conn.execute("SELECT COUNT(*) FROM v62_modules WHERE run_id=?",
                                           (study.run_id,)).fetchone()[0], 3)
