"""Recovery after a committed dynamic tool result is dropped by the transport."""
from contextlib import nullcontext
from threading import Event
import unittest
from unittest.mock import patch

from gx_core.hostobs import app_server_client as app
from gx_core.domain import clock
from gx_core.errors import LeaseExpired
from gx_core.persistence import store
from gx_core.p0 import driver
from tests import test_app_server_client, test_p0_wait_leases


class TransportReceiptTests(unittest.TestCase):
    def exercise_disconnect(self, terminal, *, processing_timeout=False):
        f = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.roots.token_budget = 10
        old_turn = f.roots.dispatch(f.task)["turn_id"]
        original = f.peer.turns[0]
        f.roots.delivery.observe("turn/started", {"threadId":f.thread, "turn":{"id":old_turn}})
        old_lease = f.binding["lease_id"]
        f.roots.active_turns[f.thread] = old_turn
        f.roots.worker_tools.append({"name": "measurement"})
        result = {"job_id": "created-once", "value": 17}

        def submit(binding, tool, args, envelope):
            f.db.execute("INSERT INTO jobs(job_id,run_id,task_id,lease_ref,capability_id,capability_version,"
                         "status,idempotency_key,submit_intent_json,input_manifest_ref,created_at)"
                         " VALUES(?,?,?,?,'measurement','1','SUCCEEDED','once','{}','input','2026-01-01')",
                         (result["job_id"], f.run, f.task, binding["lease_id"]))
            return result

        f.roots.worker_call = submit
        params = {"tool": "measurement", "arguments": {}, "threadId": f.thread,
                  "turnId": old_turn, "callId": "measurement-call"}
        pipe = test_app_server_client.MemoryTransport([{"id": 4, "method": "item/tool/call", "params": params}])
        def callback(received):
            result = f.roots._callback(received)
            if processing_timeout:
                Event().wait(2)  # Operation and its journal receipt already committed.
            return result

        settings = {"tool_processing_timeout": .2} if processing_timeout else {}
        failure = (nullcontext() if processing_timeout else
                   patch.object(pipe, "write_line", side_effect=app.AppServerDisconnected("reply lost")))
        with app.AppServerClient(transport=pipe, on_server_request=callback, **settings) as client:
            with failure:
                first_driver = driver.Driver(f.db, f.directory, f.run)
                first_driver._native, first_driver.offline = f.roots, False
                try:
                    first_driver._native_call("task", f.task, lambda _: client.run_until(lambda _: True))
                finally:
                    first_driver.close()
        self.assertEqual(f.db.execute("select count(*) from jobs").fetchone()[0], 1)
        self.assertEqual(pipe.writes, [])
        original_ack = f.db.execute("SELECT state FROM p0_root_deliveries WHERE turn_id=? AND method='turn/start'",
                                    (old_turn,)).fetchone()
        self.assertEqual(original_ack[0], "acknowledged")
        self.assertEqual(f.db.execute("SELECT count(*) FROM p0_attempt_waits WHERE reason='provider_backoff'"
                                      " AND root_key=?", (f.binding["root_key"],)).fetchone()[0], 1)
        clock.advance(2)
        original["items"].append({"type":"dynamicToolCall", "id":"measurement-call", "tool":"measurement",
                                  "arguments":{}, "status":"failed", "success":False, "contentItems":[]})
        original["items"].extend([
            {"type": "dynamicToolCall", "id": "unsettled-call", "tool": "measurement",
             "arguments": {"private": "sensitive argument"}, "status": "inProgress"},
            {"type": "dynamicToolCall", "id": "dropped-call", "tool": "measurement",
             "arguments": {"private": "sensitive argument"}, "status": "failed", "contentItems": []},
        ])
        if terminal:
            original.update(status="interrupted", completedAt=123)
            f.roots.delivery.observe("rawResponse/completed", {"threadId":f.thread, "turnId":old_turn,
                                      "responseId":"r", "usage":{"totalTokens":2}})
            f.roots.delivery.observe("thread/tokenUsage/updated", {"threadId":f.thread,"turnId":old_turn,
                                      "tokenUsage":{"total":{"totalTokens":2}}})
            f.roots.delivery.observe("turn/completed", {"threadId":f.thread,"turn":original})
        f.reopen()
        f.roots.token_budget = 10
        recovered_driver = driver.Driver(f.db, f.directory, f.run)
        recovered_driver._native, recovered_driver.offline = f.roots, False
        self.addCleanup(recovered_driver.close)
        recovered = recovered_driver._native_call("task", f.task, lambda roots: roots.dispatch(f.task))
        messages = [item for turn in f.peer.turns for item in turn["items"]
                    if item["type"] == "userMessage" and "created-once" in item["content"][0]["text"]]
        self.assertEqual(len(messages), 1, "the owner must receive the saved result")
        self.assertIn('"value":17', messages[0]["content"][0]["text"])
        message = messages[0]["content"][0]["text"]
        self.assertIn('"call_id":"unsettled-call","status":"inProgress"', message)
        self.assertIn('"call_id":"dropped-call","status":"failed"', message)
        self.assertNotIn("sensitive argument", message)
        self.assertEqual(message.count('"call_id":"measurement-call"'), 1)
        self.assertEqual(recovered["thread_id"], f.thread)
        self.assertEqual(f.db.execute("select count(*) from jobs").fetchone()[0], 1)
        released = f.db.execute("select released_at from leases where lease_id=?", (old_lease,)).fetchone()[0]
        self.assertEqual(released is not None, terminal)
        if terminal:
            with self.assertRaises(LeaseExpired):
                store.validate_lease(f.db, old_lease)
            held = store.validate_lease(f.db, recovered["lease_id"], task_id=f.task)
            self.assertEqual(held["principal"], f.thread)
        self.assertEqual(recovered["turn_id"] == old_turn, not terminal)
        sends = len(f.peer.sent)
        f.roots.dispatch(f.task)
        self.assertEqual(len(f.peer.sent), sends)

    def test_dropped_reply_returns_to_the_same_live_turn(self):
        self.exercise_disconnect(False)

    def test_dropped_reply_returns_to_owner_after_exact_turn_termination(self):
        self.exercise_disconnect(True)

    @unittest.skipUnless(hasattr(__import__("signal"), "setitimer"), "POSIX GX main-thread timer")
    def test_processing_timeout_after_commit_recovers_job_id_on_original_owner(self):
        self.exercise_disconnect(False, processing_timeout=True)
