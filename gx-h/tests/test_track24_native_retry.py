import json
import unittest
from types import SimpleNamespace

from acceptance.v62a.interleavings_fixture import draft
from gx_core.p0 import v62_modules
from .test_track22_batch2 import _set_run_mode_a
from .test_wave2_brain_autonomy import _open_wave25_study


class HostRetry(unittest.TestCase):
    def setUp(self):
        self.study = _open_wave25_study(self)
        self.lead = self.study.lead

    def emit(self, method, item):
        self.study.roots._observe(SimpleNamespace(message={"method": method, "params": {
            "threadId": self.lead.thread, "turnId": self.lead.turn, "item": item}}))

    def calls(self):
        return [json.loads(row[0]) for row in self.study.conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind=? ORDER BY event_id",
            (self.study.run_id, v62_modules.NATIVE_COMMISSION))]

    def activity(self, kind, work, thread):
        self.emit("item/completed", dict(type="subAgentActivity", kind=kind, id=work,
                  agentPath="/root/reader", agentThreadId=thread))

    def formal(self, question, key, **fields):
        return self.study.call(self.lead, "gx_open_module", dict(
            question=question, expected_output="Cited answer", input_refs=[self.study.materials[0]],
            consultation_kind="consultation", **fields), key)

    def test_followup_identifies_new_work_and_opposite_questions_are_allowed(self):
        self.activity("started", "spawn-1", "child-one")
        self.emit("rawResponseItem/completed", dict(type="function_call", namespace="collaboration",
                  name="followup_task", call_id="followup-2", arguments=json.dumps(
                      {"target": "reader", "message": "Count missing rows."})))
        self.activity("interacted", "followup-2", "child-one")
        self.activity("interacted", "send-message", "child-one")
        self.emit("rawResponseItem/completed", dict(type="function_call", namespace="collaboration",
                  name="send_message", call_id="send-message", arguments=json.dumps(
                      {"target": "reader", "message": "The labels are attached."})))
        bindings = [(fact["work_kind"], fact["work_call_id"], fact["child"], fact["pool_id"])
                    for fact in self.calls() if fact.get("child")]
        self.assertEqual(bindings, [("spawn", "spawn-1", "child-one", "oauth"),
                                    ("followup", "followup-2", "child-one", "oauth")])
        include = self.formal("Include blinded records.", "include")
        exclude = self.formal("Exclude blinded records from the sensitivity analysis.", "exclude")
        isolated = self.formal("Include blinded records.", "blind", communication="isolated")
        self.assertEqual(len({x["module_instance_id"] for x in (include, exclude, isolated)}), 3)

    def test_v1_wait_timeout_is_not_new_work(self):
        for child in ("first", "second"):
            self.emit("item/completed", dict(type="collabAgentToolCall", tool="spawnAgent", status="completed",
                      id="spawn-" + child, senderThreadId=self.lead.thread, receiverThreadIds=[child]))
        before = self.calls()
        for targets in (["first"], ["first", "second"]):
            self.emit("rawResponseItem/completed", dict(type="function_call", namespace="multi_agent_v1",
                      name="wait_agent", call_id="wait", arguments=json.dumps({"targets": targets})))
            self.emit("rawResponseItem/completed", dict(type="function_call_output", call_id="wait",
                      output=json.dumps({"status": {}, "timed_out": True})))
        self.assertEqual(self.calls(), before)
        self.assertEqual({fact["child"] for fact in before}, {"first", "second"})
        self.assertIn("module_instance_id", self.formal("Check sample labels.", "new-fallback"))

    def test_failed_same_name_spawn_cannot_rebind_original_thread(self):
        self.activity("started", "first", "child-one")
        self.emit("rawResponseItem/completed", dict(type="function_call", name="spawn_agent",
                  namespace="collaboration", call_id="collision", arguments=json.dumps(
                      {"task_name": "reader", "message": "Count missing source rows."})))
        self.emit("rawResponseItem/completed", dict(type="function_call_output", call_id="collision",
                  output="agent task name already exists"))
        bound = [fact for fact in self.calls() if fact.get("child")]
        self.assertEqual([(fact["work_call_id"], fact["child"]) for fact in bound], [("first", "child-one")])
        self.assertIn("module_instance_id", self.formal("Count missing source rows.", "independent"))

    def test_oauth_native_consultation_allows_kimi_module_guidance_and_blind_audit(self):
        _set_run_mode_a(self.study.conn, self.study.run_id, self.study.state)
        self.activity("started", "native-consult", "labels-reader")
        self.assertEqual(self.calls()[-1]["pool_id"], "oauth")
        args = dict(question="Check coverage of the blinded input records.", expected_output="A sourced comparison",
                    input_refs=self.study.materials)
        opened = self.study.call(self.lead, "gx_open_module", dict(args, seat_category="compute_design"), "cross")
        blind = self.study.call(self.lead, "gx_open_module", dict(
            args, communication="isolated", seat_category="evidence_audit"), "blind")
        self.assertEqual((opened["seat_spec"]["pool_id"], blind["seat_spec"]["pool_id"]), ("kimi", "oauth"))
        self.assertEqual(blind["effective_grant"]["communication"], "isolated")
        worker = self.study.next_actor(opened["scope"])
        ask = self.study.call(worker, "gx_request_guidance", {
            "reason": "Which public input should I compare first?", "operation_key": "ask"}, "ask")
        self.assertEqual(ask["requester_pool_id"], "kimi")
        self.study.call(self.lead, "gx_decide_revision", {"decision": draft()}, "take-request")
        parent = self.study.next_actor("run")
        answer = self.study.call(parent, "gx_reply_module", {
            "module_instance_id": opened["module_instance_id"], "message": "Begin with the first record.",
            "operation_key": "reply"}, "reply")
        self.assertEqual((answer["resume_pool_id"], answer["resume_thread_id"]), ("kimi", worker.thread))
