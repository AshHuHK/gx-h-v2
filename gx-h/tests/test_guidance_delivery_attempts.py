"""A revised module brief must reach its own task attempt, including on a reused thread."""
import unittest
from unittest.mock import patch

from acceptance.v62a.interleavings_fixture import Actor, draft
from gx_core.p0 import module_guidance, terminal_products, v6_native
from gx_core.persistence import store
from gx_core.teams.service import TeamService
from tests.test_wave2_brain_autonomy import _complete_turn, _open_adhoc_module, _open_wave25_study


class GuidanceDeliveryAttempts(unittest.TestCase):
    def test_retry_on_same_thread(self):
        self.exercise_retry(retire_thread=False)

    def test_retry_on_successor_thread(self):
        self.exercise_retry(retire_thread=True)

    def test_existing_unversioned_retry_receipt(self):
        self.exercise_retry(retire_thread=False, historical_receipt=True)

    def exercise_retry(self, *, retire_thread, historical_receipt=False):
        study = _open_wave25_study(self)
        roots = study.roots
        ref = study.materials[1]
        module = _open_adhoc_module(study, "inspect-record", inputs=[ref])
        worker = study.next_actor(module["scope"])
        ask = study.call(worker, module_guidance.REQUEST_TOOL, {"reason": "Clarify the record."}, "ask")
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "wait")
        lead = study.next_actor("run")
        reply = study.call(lead, module_guidance.REPLY_TOOL,
                           {"module_instance_id": module["module_instance_id"], "message": "Inspect its provenance."},
                           "reply")
        task = reply["continuation_task_id"]
        sent = []

        def host(method, params, **kwargs):
            if method == "thread/read":
                return {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}
            if method == "thread/start":
                return {"thread": {"id": "retry-thread", "cwd": params["cwd"], "environments": []},
                        "modelProvider": params["modelProvider"], "model": params["model"],
                        "reasoningEffort": params["config"]["model_reasoning_effort"],
                        "approvalPolicy": "never", "sandbox": {"type": "readOnly", "networkAccess": False}}
            if method == "turn/start":
                sent.append((params["threadId"], params["input"][0]["text"]))
                turn = f"guidance-turn-{len(sent)}"
                roots.active_turns[params["threadId"]] = turn
                return {"turn": {"id": turn}}
            self.fail(f"Unexpected host request {method}")

        _complete_turn(roots, worker.thread, worker.turn, 100)
        self.enterContext(patch.object(roots, "_request", side_effect=host))
        self.enterContext(patch.object(roots, "_resume", side_effect=roots.loaded.add))
        if historical_receipt:
            # An older host failed before its first send, then used the bare ID on attempt 2.
            original = roots._claim(task)
            TeamService(study.conn).recover_failed_attempt(task_id=task, lease_ref=original["lease_id"],
                                                           reason="Host exited before sending.")
            legacy = "guidance:" + ask["guidance_id"]
            with patch.object(roots, "_guidance_delivery_id", return_value=legacy):
                historical = roots.dispatch(task)
            recovered = roots.dispatch(task)
            self.assertEqual((recovered["attempt"], recovered["turn_id"]), (2, historical["turn_id"]))
            self.assertEqual(len(sent), 1)
            return
        first = roots.dispatch(task)
        self.assertEqual(first["turn_id"], roots.dispatch(task)["turn_id"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(study.conn.execute("SELECT event_id FROM p0_root_deliveries WHERE turn_id=?",
                                           (first["turn_id"],)).fetchone()[0], "guidance:" + ask["guidance_id"])
        actor = Actor(task, first["lease_id"], worker.scope, first["thread_id"], first["turn_id"])
        study.call(actor, "gx_read_artifact", {"ref": ref}, "read-before-retry")
        with store.transaction(study.conn):
            self.assertEqual(TeamService(study.conn).recover_failed_attempt(
                task_id=task, lease_ref=first["lease_id"], reason="Revise the module report."), "READY")
            if retire_thread:
                terminal_products.TerminalProducts(roots).record(actor.thread, actor.turn, "report", "GX_REPAIR_LIMIT")
        _complete_turn(roots, actor.thread, actor.turn, 200)

        retry = roots.dispatch(task)
        self.assertEqual(retry["attempt"], 2)
        self.assertEqual(retry["task_id"], task)
        self.assertEqual(retry["thread_id"] == actor.thread, not retire_thread)
        self.assertNotEqual(retry["turn_id"], first["turn_id"])
        self.assertEqual(roots.dispatch(task)["turn_id"], retry["turn_id"])
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[-1], (retry["thread_id"], retry["brief"]))
        self.assertNotEqual(first["brief"], retry["brief"])
        self.assertIn("gx_read_artifact", v6_native.brief(retry)["operations"][-1]["tool"])

        # The old host can repeat a completion after the new lease is already active.
        roots._ended_turn(actor.thread, {"id": actor.turn, "status": "completed"})
        active = study.conn.execute("SELECT attempt, lease_id, status FROM tasks WHERE task_id=?", (task,)).fetchone()
        self.assertEqual(tuple(active), (2, retry["lease_id"], "CLAIMED"))
        roots._ended_turn(retry["thread_id"], {"id": retry["turn_id"], "status": "completed"})
        self.assertEqual(study.conn.execute("SELECT status FROM tasks WHERE task_id=?", (task,)).fetchone()[0], "READY")
