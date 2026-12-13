"""A GX worker must not start an autonomous, unreserved turn on cold attach."""
import unittest
from unittest.mock import patch

from gx_core.errors import HoldActive, OutcomeUnknown, ScopeDenied
from gx_core.p0 import transport_goal, waits
from gx_core.persistence import store
from tests import test_p0_wait_leases


class ColdGoal(unittest.TestCase):
    def setUp(self):
        f = self.fixture = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        r = self.roots = f.roots
        r.token_budget = 10
        turn = r.dispatch(f.task)["turn_id"]
        r.loaded.clear()
        r.active_turns.clear()
        self.thread = {"id": f.thread, "cwd": f.binding["cwd"], "status": {"type": "notLoaded"}}
        self.turn = {"id": turn, "status": "interrupted", "completedAt": None}
        self.goal = dict(threadId=f.thread, status="active", tokenBudget=10, timeUsedSeconds=5, createdAt=12345,
                         tokensUsed=3, objective=f"Submit the independently validated product for GX task {f.task}.")
        self.calls = []
        self.receipt_override = {}
        self.stub_native(r)

    def stub_native(self, r):
        r._request = self.request
        for owner, method in ((r.delivery, "attached"), (r.delivery, "reconcile"), (r, "_verify_settings")):
            self.enterContext(patch.object(owner, method))
        self.enterContext(patch.object(r, "_settings", return_value={"config": {"features.goals": True}}))

    def disconnect(self):
        key = self.fixture.binding["root_key"]
        waits.begin(self.fixture.db, key, "provider_backoff", "transport:" + key, turn_id=self.turn["id"])

    def request(self, method, params):
        self.assertFalse(self.fixture.db.in_transaction)
        self.calls.append(method)
        if method == "thread/read":
            return {"thread": self.thread}
        if method == "thread/turns/list":
            return {"data": [self.turn], "nextCursor": None}
        if method == "thread/items/list":
            return {"data": [], "nextCursor": None}
        if method == "thread/goal/get":
            return {"goal": self.goal}
        if method == "thread/goal/set":
            self.assertEqual(params, dict(threadId=self.fixture.thread, status="paused", origin="automatic"))
            self.goal = {**self.goal, "status": "paused"}
            return {"goal": {**self.goal, **self.receipt_override}}
        if method == "turn/start":
            return self.fixture.peer._request(method, params)
        self.assertEqual(method, "thread/resume")
        self.assertTrue(params["config"]["features.goals"])
        return {"thread": {**self.thread, "turns": [self.turn]}}

    def crash_before_confirmation(self):
        self.disconnect()
        append = store.append_event

        def inject(*args, **kwargs):
            if kwargs["kind"] == "p0.transport.goal_paused":
                raise SystemExit("lost after pause RPC")
            return append(*args, **kwargs)

        f = self.fixture
        with patch.object(store, "append_event", side_effect=inject), self.assertRaises(SystemExit):
            self.roots.reconcile_meter(f.thread)
        self.assertEqual(self.goal["status"], "paused")
        self.assertNotIn("thread/resume", self.calls)
        self.reopen()

    def reopen(self):
        f = self.fixture
        f.peer.turns[0].update(self.turn)
        f.reopen()
        self.roots = f.roots
        self.roots.token_budget = 10
        self.roots.loaded.clear()
        self.stub_native(self.roots)

    def test_crash_after_pause_rpc_reopens_once_without_repeating_pause_or_original_turn(self):
        self.crash_before_confirmation()
        f, r = self.fixture, self.roots
        r.reconcile_meter(f.thread)
        event = transport_goal.latest_event(r, f.binding, self.turn["id"])
        self.assertTrue(store.loads(event, "payload_json")["recovered"])
        self.settle_first_turn()
        self.thread["status"]["type"] = "idle"
        resumed = r.dispatch(f.task)
        self.assertNotEqual(resumed["lease_id"], f.binding["lease_id"])
        self.assertNotEqual(resumed["turn_id"], self.turn["id"])
        self.assertEqual(r.dispatch(f.task)["turn_id"], resumed["turn_id"])
        self.assertEqual(self.calls.count("thread/goal/set"), 1)
        self.assertEqual([method for method, _ in f.peer.sent], ["turn/start", "turn/start"])
        self.assertIn("GX recovered this task", f.peer.sent[-1][1]["input"][0]["text"])
        events = f.db.execute("SELECT kind FROM events WHERE kind LIKE 'p0.transport.%' ORDER BY event_id")
        self.assertEqual([e[0] for e in events], [
            "p0.transport.goal_pause_requested", "p0.transport.goal_paused", "p0.transport.lease_reissued"])

    def settle_first_turn(self):
        f, r = self.fixture, self.roots
        turn = {"threadId": f.thread, "turnId": self.turn["id"]}
        r.delivery.observe("turn/started", {"threadId": f.thread, "turn": {"id": self.turn["id"]}})
        r.delivery.observe("rawResponse/completed", {**turn, "responseId": "first", "usage": {"totalTokens": 3}})
        r.delivery.observe("thread/tokenUsage/updated", {**turn, "tokenUsage": {"total": {"totalTokens": 3}}})
        r.delivery.observe("turn/completed", {"threadId": f.thread, "turn": self.turn})

    def test_intent_committed_before_send_never_suffices_to_grant_handoff(self):
        self.disconnect()
        f = self.fixture

        def crash_before_send(method, params):
            if method == "thread/goal/set":
                self.assertFalse(f.db.in_transaction)
                raise SystemExit("lost before send")
            return self.request(method, params)

        with patch.object(self.roots, "_request", side_effect=crash_before_send), self.assertRaises(SystemExit):
            self.roots._resume(f.thread)
        self.reopen()
        self.assertEqual(self.goal["status"], "active")
        request = transport_goal.latest_event(self.roots, f.binding, self.turn["id"])
        self.assertEqual(request["kind"], "p0.transport.goal_pause_requested")
        self.assertNotIn(self.goal["objective"], request["payload_json"])
        self.assertFalse(self.roots._paused_for_transport(f.binding, self.turn["id"]))
        self.roots._resume(f.thread)
        self.assertEqual(self.calls.count("thread/goal/set"), 1)
        self.assertTrue(self.roots._paused_for_transport(f.binding, self.turn["id"]))
        event = transport_goal.latest_event(self.roots, f.binding, self.turn["id"])
        self.assertFalse(store.loads(event, "payload_json")["recovered"])
        self.assertEqual(store.loads(event, "payload_json")["request_id"], request["event_id"])
        self.assertEqual(f.db.execute("SELECT count(*) FROM events WHERE kind="
                                      "'p0.transport.goal_pause_requested'").fetchone()[0], 1)

    def test_orphan_pause_without_request_does_not_authorize_retry(self):
        self.disconnect()
        self.goal["status"] = "paused"
        f = self.fixture
        self.roots._resume(f.thread)
        self.assertIsNone(transport_goal.latest_event(self.roots, f.binding, self.turn["id"]))
        with self.assertRaises(HoldActive):
            self.roots._restore_transport_turn(f.binding)
        f.assert_owned()

    def test_gx_pause_or_park_during_cold_read_blocks_set_and_attach(self):
        self.disconnect()
        f = self.fixture
        for change in ("manual_pause", "park_job"):
            with self.subTest(change=change):
                def park(method, params):
                    result = self.request(method, params)
                    if method == "thread/turns/list":
                        if change == "park_job":
                            f.job()
                        else:
                            with store.transaction(f.db):
                                self.roots.queue_turn_pause(f.thread, self.turn["id"])
                    return result

                with patch.object(self.roots, "_request", side_effect=park), self.assertRaises(HoldActive):
                    self.roots._resume(f.thread)
                self.assertNotIn("thread/goal/set", self.calls)
                self.assertNotIn("thread/resume", self.calls)
                self.assertIsNone(transport_goal.latest_event(self.roots, f.binding, self.turn["id"]))
                if change == "manual_pause":
                    f.db.execute("UPDATE p0_roots SET goal_desired=NULL WHERE thread_id=?", (f.thread,))

    def check_closed_turn_pause(self, status):
        self.disconnect()
        self.turn.update(status=status, completedAt=1000)
        f = self.fixture

        def check_intent(method, params):
            if method == "thread/goal/set":
                request = transport_goal.latest_event(self.roots, f.binding, self.turn["id"])
                self.assertIsNotNone(request)
                self.assertEqual(request["kind"], "p0.transport.goal_pause_requested")
                self.assertEqual(store.loads(request, "payload_json")["turn_status"], status)
            return self.request(method, params)

        with patch.object(self.roots, "_request", side_effect=check_intent):
            self.roots._resume(f.thread)
        self.assertEqual(self.calls.count("thread/goal/set"), 1)
        self.assertFalse(self.roots._paused_for_transport(f.binding, self.turn["id"]))

    def test_already_parked_worker_disarms_goal_for_exact_job_wake_without_transport_retry(self):
        f = self.fixture
        f.job()
        self.disconnect()
        self.settle_first_turn()
        f.finish_job()
        self.reopen()

        def attach(method, params):
            result = self.request(method, params)
            if method == "thread/resume":
                self.thread["status"]["type"] = "idle"
            return result

        with patch.object(self.roots, "_request", side_effect=attach):
            wake = self.roots.wake_job(f.task, "external-1")
        self.assertEqual(self.roots.wake_job(f.task, "external-1")["turn_id"], wake["turn_id"])
        self.assertEqual(self.calls.count("thread/goal/set"), 1)
        self.assertEqual(len(f.peer.sent), 2)
        self.assertIn("GX job external-1", f.peer.sent[-1][1]["input"][0]["text"])
        owner = self.roots._binding(f.thread)
        self.assertIsNone(owner["wait_job_id"])
        self.assertFalse(self.roots._paused_for_transport(owner, self.turn["id"]))
        f.assert_owned()

    def test_completed_turn_pause_requires_intent_without_interruption_proof(self):
        self.check_closed_turn_pause("completed")

    def test_failed_turn_pause_requires_intent_without_interruption_proof(self):
        self.check_closed_turn_pause("failed")

    def test_pause_accepts_advancing_time_and_rejects_regression(self):
        self.disconnect()
        self.receipt_override = {"timeUsedSeconds": self.goal["timeUsedSeconds"] + 1}
        self.roots._resume(self.fixture.thread)
        self.reopen()
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.goal["timeUsedSeconds"] += 1
        self.roots._resume(self.fixture.thread)
        self.assertEqual(self.calls.count("thread/goal/set"), 1)

    def test_recovered_pause_accepts_advancing_time_and_rejects_regression(self):
        self.crash_before_confirmation()
        self.goal["timeUsedSeconds"] -= 1
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.goal["timeUsedSeconds"] += 2
        self.roots._resume(self.fixture.thread)
        self.assertTrue(self.roots._paused_for_transport(self.fixture.binding, self.turn["id"]))
        self.assertEqual(self.calls.count("thread/goal/set"), 1)

    def test_new_owner_or_turn_cannot_inherit_intent(self):
        self.crash_before_confirmation()
        f, r = self.fixture, self.roots
        for field in ("thread_id", "task_id", "lease_id"):
            with self.subTest(field=field):
                self.assertIsNone(transport_goal.latest_event(r, {**f.binding, field: "other"}, self.turn["id"]))
        self.assertIsNone(transport_goal.latest_event(r, f.binding, "other"))
        self.turn["id"] = "other"
        with self.assertRaises(OutcomeUnknown):
            r._resume(f.thread)
        self.assertNotIn("thread/resume", self.calls)
        f.assert_owned()

    def test_lease_fenced_during_pause_rpc_does_not_receive_confirmation(self):
        self.disconnect()
        f = self.fixture

        def fence(method, params):
            result = self.request(method, params)
            if method == "thread/goal/set":
                f.db.execute("UPDATE tasks SET lease_id=NULL WHERE task_id=?", (f.task,))
            return result

        with patch.object(self.roots, "_request", side_effect=fence), self.assertRaises(ScopeDenied):
            self.roots._resume(f.thread)
        self.assertFalse(self.roots._paused_for_transport(f.binding, self.turn["id"]))
        self.assertNotIn("thread/resume", self.calls)

    def test_gx_pause_during_restart_blocks_adoption(self):
        self.crash_before_confirmation()
        f, r = self.fixture, self.roots
        with store.transaction(f.db):
            r.queue_turn_pause(f.thread, self.turn["id"])
        r._resume(f.thread)
        self.assertFalse(r._paused_for_transport(f.binding, self.turn["id"]))
        with self.assertRaises(HoldActive):
            r._restore_transport_turn(r._binding(f.thread))
        f.assert_owned()

    def test_explicit_external_pause_cannot_be_adopted_during_restart(self):
        self.crash_before_confirmation()
        self.goal["origin"] = "user"
        with self.assertRaises(ScopeDenied):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/resume", self.calls)
        self.assertFalse(self.roots._paused_for_transport(self.fixture.binding, self.turn["id"]))

    def test_changed_lease_owner_or_replaced_active_goal_blocks_retry(self):
        self.crash_before_confirmation()
        f = self.fixture
        self.goal.update(status="active", createdAt=self.goal["createdAt"] + 1)
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(f.thread)
        self.goal.update(status="paused", createdAt=self.goal["createdAt"] - 1)
        f.db.execute("UPDATE leases SET owner='other' WHERE lease_id=?", (f.binding["lease_id"],))
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(f.thread)
        self.assertNotIn("thread/resume", self.calls)
        self.assertEqual(self.calls.count("thread/goal/set"), 1)
        self.assertFalse(self.roots._paused_for_transport(f.binding, self.turn["id"]))

    def test_unverifiable_goal_never_mints_request(self):
        self.disconnect()
        self.goal.pop("createdAt")
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        self.assertIsNone(transport_goal.latest_event(self.roots, self.fixture.binding, self.turn["id"]))

    def test_lease_owner_change_after_confirmation_fences_dispatch(self):
        self.disconnect()
        f = self.fixture
        self.roots._resume(f.thread)
        self.thread["status"]["type"] = "idle"
        f.db.execute("UPDATE leases SET owner='other' WHERE lease_id=?", (f.binding["lease_id"],))
        with self.assertRaises(HoldActive):
            self.roots.dispatch(f.task)
        self.assertEqual(len(f.peer.sent), 1)
        f.assert_owned()

    def test_stale_goal_does_not_match_request_or_prior_confirmation(self):
        self.crash_before_confirmation()
        f = self.fixture
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                if confirmed:
                    self.roots._resume(f.thread)
                    self.reopen()
                self.goal["createdAt"] += 1
                with self.assertRaises(OutcomeUnknown):
                    self.roots._resume(f.thread)
                self.goal["createdAt"] -= 1
                f.assert_owned()

    def test_meter_attach_pauses_only_after_matching_a_disconnected_worker(self):
        self.disconnect()
        self.roots.reconcile_meter(self.fixture.thread)
        self.assertEqual(self.goal["status"], "paused")
        self.assertLess(self.calls.index("thread/read"), self.calls.index("thread/goal/set"))
        self.assertLess(self.calls.index("thread/goal/set"), self.calls.index("thread/resume"))
        self.assertEqual(self.calls.count("thread/goal/set"), 1)

    def test_healthy_turn_keeps_its_goal(self):
        self.disconnect()
        self.thread["status"]["type"] = "active"
        self.turn["status"] = "inProgress"
        self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        self.assertEqual(self.roots.active_turns[self.fixture.thread], self.turn["id"])

    def test_ordinary_attachment_adds_no_goal_rpcs(self):
        self.roots._resume(self.fixture.thread)
        self.assertEqual(self.calls, ["thread/resume"])

    def test_mismatched_identity_never_mutates_or_resumes(self):
        self.disconnect()
        self.thread["cwd"] = "/different"
        with self.assertRaises(ScopeDenied):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        self.assertNotIn("thread/resume", self.calls)

    def test_foreign_active_goal_is_not_modified(self):
        self.disconnect()
        self.goal["objective"] = "Another owner's goal"
        with self.assertRaises(ScopeDenied):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        self.assertNotIn("thread/resume", self.calls)

    def test_bad_goal_receipt_blocks_attach(self):
        self.disconnect()
        self.receipt_override = {"tokensUsed": 0}
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/resume", self.calls)
        self.reopen()
        self.roots._resume(self.fixture.thread)
        with self.assertRaises(HoldActive):
            self.roots._restore_transport_turn(self.fixture.binding)
        self.fixture.assert_owned()

    def reject_replaced_goal(self):
        self.disconnect()
        self.receipt_override = {"createdAt": self.goal["createdAt"] + 1}
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.goal.update(status="active", **self.receipt_override)
        self.receipt_override.clear()

    def assert_active_retry_fenced(self):
        f = self.fixture
        resume_count = self.calls.count("thread/resume")
        for _ in range(2):
            self.reopen()
            with self.assertRaises(OutcomeUnknown):
                self.roots._resume(f.thread)
            self.assertEqual(self.goal["status"], "active")
            self.assertEqual(self.calls.count("thread/goal/set"), 1)
            self.assertEqual(self.calls.count("thread/resume"), resume_count)
            self.assertFalse(self.roots._paused_for_transport(f.binding, self.turn["id"]))
        events = f.db.execute("SELECT kind FROM events WHERE kind LIKE 'p0.transport.%' ORDER BY event_id")
        kinds = [event[0] for event in events]
        self.assertEqual(kinds.count("p0.transport.goal_pause_requested"), 1)
        self.assertEqual(kinds.count("p0.transport.goal_pause_rejected"), 1)
        f.assert_owned()

    def test_rejected_pause_cannot_be_reissued_for_a_replaced_active_goal(self):
        self.reject_replaced_goal()
        self.assert_active_retry_fenced()

    def test_a_later_job_park_cannot_clear_the_same_turns_rejection(self):
        self.reject_replaced_goal()
        self.fixture.job()
        self.assert_active_retry_fenced()

    def test_reactivation_revokes_confirmation_without_a_second_pause(self):
        self.disconnect()
        f = self.fixture
        self.roots._resume(f.thread)
        self.assertTrue(self.roots._paused_for_transport(f.binding, self.turn["id"]))
        self.goal["status"] = "active"
        self.assert_active_retry_fenced()
        # A subsequent external pause must not revive the old GX handoff.
        self.goal["status"] = "paused"
        self.reopen()
        self.roots._resume(f.thread)
        with self.assertRaises(HoldActive):
            self.roots._restore_transport_turn(f.binding)
        f.assert_owned()

    def test_interruption_without_scoped_goal_proof_still_waits(self):
        self.disconnect()
        with self.assertRaises(HoldActive):
            self.roots._restore_transport_turn(self.fixture.binding)
        self.assertEqual(self.calls, ["thread/turns/list"])

    def test_preexisting_manual_pause_never_grants_a_retry(self):
        self.disconnect()
        self.fixture.db.execute("UPDATE p0_roots SET goal_desired='paused' WHERE root_key=?",
                                (self.fixture.binding["root_key"],))
        self.goal["status"] = "paused"
        self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        with self.assertRaises(HoldActive):
            self.roots._restore_transport_turn(self.roots._binding(self.fixture.thread))

    def test_older_wait_does_not_match_a_new_turn(self):
        self.disconnect()
        self.fixture.db.execute("UPDATE p0_attempt_waits SET turn_id='earlier-turn'")
        self.roots._resume(self.fixture.thread)
        self.assertEqual(self.calls, ["thread/resume"])

    def test_newer_turn_never_inherits_transport_pause(self):
        self.disconnect()
        self.turn["id"] = "new-turn"
        with self.assertRaises(OutcomeUnknown):
            self.roots._resume(self.fixture.thread)
        self.assertNotIn("thread/goal/set", self.calls)
        self.assertNotIn("thread/resume", self.calls)

    def test_cold_interruption_requires_idle_before_reissuing_lease(self):
        self.disconnect()
        f, r = self.fixture, self.roots
        r._resume(f.thread)
        r._ended_turn(f.thread, self.turn)
        owner = r._binding(f.thread)
        self.assertEqual(owner["goal_desired"], f.binding["goal_desired"])
        with patch.object(r, "_send_saved_turn") as send:
            with self.assertRaises(HoldActive):
                r._restore_transport_turn(owner)  # still not loaded according to the peer
            send.assert_not_called()
            self.assertEqual(r._binding(f.thread)["lease_id"], owner["lease_id"])
            self.thread["status"]["type"] = "idle"
            r._restore_transport_turn(owner)
            send.assert_called_once()
            self.assertTrue(send.call_args.kwargs["terminal"])
            self.assertNotEqual(send.call_args.args[0]["lease_id"], owner["lease_id"])
            self.assertEqual(send.call_args.args[0]["task_id"], f.task)

    def test_manual_pause_after_cold_read_fences_retry(self):
        self.disconnect()
        f, r = self.fixture, self.roots
        r._resume(f.thread)
        self.thread["status"]["type"] = "idle"
        owner = r._binding(f.thread)
        f.db.execute("UPDATE p0_roots SET goal_desired='paused' WHERE root_key=?", (owner["root_key"],))
        with self.assertRaises(HoldActive):
            r._restore_transport_turn(owner)
        self.assertEqual(r._binding(f.thread)["lease_id"], owner["lease_id"])
