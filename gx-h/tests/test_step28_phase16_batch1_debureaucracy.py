"""Phase 16 De-Bureaucracy Batch 1 regression tests:
1. #3 Stale old-turn turn/completed (before & after new turn/started) cannot release new lease B;
   genuine failure of B still releases B.
2. #1 Live pure-read timeout does not trigger is_pool_loss / close() and retires request_id;
   stateful/write timeouts still isolate/disconnect; reconcile_costs skips settled ESTIMATED turns.
3. #2 Elapsed terminal HELD turns settle once provisionally in waits.prepare_delivery and
   root_delivery._reserve while keeping in-flight/child/conflict/pre-grace holds intact.
4. Blind Spot #1 Child turn/started lacking rootTurnId after metadata_verified=1 triggers
   pre-verification and eliminates verifying_native_child burst failures.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core import budgets
from gx_core.domain import clock
from gx_core.errors import HoldActive
from gx_core.hostobs.app_server_client import (
    AppServerClient,
    AppServerDisconnected,
    AppServerTimeout,
    AppServerToolTimeout,
    ReceivedMessage,
    is_live_read_timeout,
    is_pool_loss,
)
from gx_core.orchestration import run_mode
from gx_core.p0 import driver as driver_mod
from gx_core.p0 import metering, v6_branch_budget, v6_native, waits
from gx_core.persistence import store
from tests import test_p0_meter_recovery, test_p0_wait_leases, test_phase15_cold_goal, test_step19_phase7_lifecycle


class _DummyClient:
    def __init__(self, closed=False):
        self.is_closed = closed
        self.retired = []

    def retire(self, request_id):
        self.retired.append(request_id)
        return True


class StaleTurnLeaseOwnershipTests(unittest.TestCase):
    def _setup_reissued_decision_root(self):
        cg = test_phase15_cold_goal.ColdGoal("test_orphan_pause_without_request_does_not_authorize_retry")
        self.addCleanup(cg.doCleanups)
        cg.setUp()
        f, r = cg.fixture, cg.roots
        r.mode = run_mode.GOAL
        f.db.execute(
            "UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
            (json.dumps([v6_native.DECIDE]), f.thread),
        )
        f.db.commit()
        cg.disconnect()
        f.peer.turns[0].update(cg.turn)
        cg.settle_first_turn()
        cg.thread["status"]["type"] = "idle"
        r.loaded.add(f.thread)
        r.active_turns.pop(f.thread, None)
        with patch.object(v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail):
            resumed = r._restore_transport_turn(r._binding(f.thread))
        return cg, f, r, resumed

    def test_stale_old_turn_after_new_turn_started_cannot_release_new_lease(self):
        cg, f, r, resumed = self._setup_reissued_decision_root()
        new_lease = resumed["lease_id"]
        new_turn = resumed["turn_id"]
        r._observe(ReceivedMessage(10, {"method": "turn/started", "params": {"threadId": f.thread, "turn": {"id": new_turn}}}))
        self.assertEqual(r.active_turns.get(f.thread), new_turn)

        # Late interrupted notification for old turn A arrives AFTER B started.
        r._observe(ReceivedMessage(11, {"method": "turn/completed", "params": {"threadId": f.thread, "turn": dict(cg.turn)}}))

        task = f.db.execute("SELECT status, lease_id FROM tasks WHERE task_id=?", (f.task,)).fetchone()
        self.assertEqual((task["status"], task["lease_id"]), ("CLAIMED", new_lease))
        self.assertEqual(r.active_turns.get(f.thread), new_turn)
        self.assertEqual(f.db.execute("SELECT count(*) FROM science_settlements").fetchone()[0], 0)
        lease = f.db.execute("SELECT released_at FROM leases WHERE lease_id=?", (new_lease,)).fetchone()
        self.assertIsNone(lease["released_at"])

    def test_stale_old_turn_before_new_turn_started_cannot_release_new_lease(self):
        for stale_status in ("interrupted", "failed"):
            with self.subTest(stale_status=stale_status):
                cg, f, r, resumed = self._setup_reissued_decision_root()
                new_lease = resumed["lease_id"]
                self.assertNotIn(f.thread, r.active_turns)

                stale_turn = {**cg.turn, "status": stale_status}
                r._observe(ReceivedMessage(12, {"method": "turn/completed", "params": {"threadId": f.thread, "turn": stale_turn}}))

                task = f.db.execute("SELECT status, lease_id FROM tasks WHERE task_id=?", (f.task,)).fetchone()
                self.assertEqual((task["status"], task["lease_id"]), ("CLAIMED", new_lease))
                self.assertEqual(f.db.execute("SELECT count(*) FROM science_settlements").fetchone()[0], 0)
                lease = f.db.execute("SELECT released_at FROM leases WHERE lease_id=?", (new_lease,)).fetchone()
                self.assertIsNone(lease["released_at"])

    def test_stale_old_turn_before_recovery_send_cannot_release_reissued_lease(self):
        cg, f, r, resumed = self._setup_reissued_decision_root()
        new_lease = resumed["lease_id"]
        # Simulate the narrow window after lease_reissued committed before B's turn/start row existed.
        f.db.execute("DELETE FROM p0_root_deliveries WHERE thread_id=? AND turn_id=?", (f.thread, resumed["turn_id"]))
        f.db.commit()

        r._observe(ReceivedMessage(13, {"method": "turn/completed", "params": {"threadId": f.thread, "turn": dict(cg.turn)}}))
        task = f.db.execute("SELECT status, lease_id FROM tasks WHERE task_id=?", (f.task,)).fetchone()
        self.assertEqual((task["status"], task["lease_id"]), ("CLAIMED", new_lease))
        self.assertEqual(f.db.execute("SELECT count(*) FROM science_settlements").fetchone()[0], 0)

    def test_genuine_failure_of_new_turn_still_releases_new_lease(self):
        cg, f, r, resumed = self._setup_reissued_decision_root()
        new_lease = resumed["lease_id"]
        new_turn = resumed["turn_id"]
        r._observe(ReceivedMessage(20, {"method": "turn/started", "params": {"threadId": f.thread, "turn": {"id": new_turn}}}))
        r._observe(ReceivedMessage(21, {"method": "turn/completed", "params": {"threadId": f.thread, "turn": {"id": new_turn, "status": "failed"}}}))

        task = f.db.execute("SELECT status, lease_id FROM tasks WHERE task_id=?", (f.task,)).fetchone()
        self.assertEqual((task["status"], task["lease_id"]), ("READY", None))
        lease = f.db.execute("SELECT released_at FROM leases WHERE lease_id=?", (new_lease,)).fetchone()
        self.assertIsNotNone(lease["released_at"])
        self.assertEqual(
            [row[0] for row in f.db.execute("SELECT kind FROM science_settlements").fetchall()],
            ["infrastructure_failure"],
        )


class LiveReadTimeoutAndReconcileCostsTests(unittest.TestCase):
    def test_is_pool_loss_distinguishes_live_pure_read_from_stateful_or_closed_timeout(self):
        open_cli = _DummyClient(closed=False)
        closed_cli = _DummyClient(closed=True)

        read_to = AppServerTimeout("read timeout", request_id=7)
        read_to.timeout_stage = "read"
        read_to.rpc_method = "thread/turns/list"
        self.assertTrue(is_live_read_timeout(open_cli, read_to))
        self.assertFalse(is_pool_loss(open_cli, read_to))
        self.assertFalse(is_live_read_timeout(closed_cli, read_to))
        self.assertTrue(is_pool_loss(closed_cli, read_to))

        for method in ("thread/resume", "turn/start", "turn/interrupt", "thread/goal/set", None):
            err = AppServerTimeout("timeout", request_id=8)
            err.timeout_stage = "read"
            err.rpc_method = method
            self.assertFalse(is_live_read_timeout(open_cli, err), method)
            self.assertTrue(is_pool_loss(open_cli, err), method)

        write_to = AppServerTimeout("write timeout", request_id=9)
        write_to.timeout_stage = "write"
        write_to.rpc_method = "thread/turns/list"
        self.assertFalse(is_live_read_timeout(open_cli, write_to))
        self.assertTrue(is_pool_loss(open_cli, write_to))

        tool_to = AppServerToolTimeout("tool timeout", request_id=10)
        tool_to.timeout_stage = "read"
        tool_to.rpc_method = "thread/turns/list"
        self.assertFalse(is_live_read_timeout(open_cli, tool_to))
        self.assertTrue(is_pool_loss(open_cli, tool_to))

        disc = AppServerDisconnected("eof")
        self.assertTrue(is_pool_loss(open_cli, disc))

    def test_driver_live_read_timeout_defers_without_killing_healthy_server_and_retires_id(self):
        f = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        drv = driver_mod.Driver(f.db, f.directory, f.run)
        drv.offline = False
        cli = _DummyClient(closed=False)

        class _FakeNative:
            clients = {}
            terminal_products = None
            _pool_losses = {}
            _pool_retry_at = {}

        drv._native = _FakeNative()
        drv._sent[("task-1", 1)] = "t1"
        drv._checked_costs.add(("thr-1", False))
        closed = []
        drv.close = lambda: closed.append(True)

        def fail_read(_native):
            err = AppServerTimeout("slow read", request_id=42)
            err.timeout_stage = "read"
            err.rpc_method = "thread/items/list"
            err.gx_live_read_timeout = True
            err.gx_live_read_client = cli
            raise err

        res = drv._native_call("usage", "thr-x", fail_read)
        self.assertIs(res, driver_mod._DEFERRED)
        self.assertEqual(cli.retired, [42])
        self.assertEqual(closed, [])
        self.assertIn(("task-1", 1), drv._sent)
        self.assertIn(("thr-1", False), drv._checked_costs)
        self.assertEqual(drv._backoff, "")
        self.assertFalse(drv._waits[("usage", "thr-x")]["disconnected"])

    def test_driver_dual_pool_live_read_timeout_retires_pool_b_when_pool_a_tracks_same_id(self):
        f = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        drv = driver_mod.Driver(f.db, f.directory, f.run)
        drv.offline = False
        cli_a = _DummyClient(closed=False)
        cli_b = _DummyClient(closed=False)

        class _FakeTP:
            late_rpcs = {("pool_a", 42): ("thread/turns/list", "thr-a", None, 1)}

        class _FakeNative:
            clients = {"pool_a": cli_a, "pool_b": cli_b}
            terminal_products = _FakeTP()
            _pool_losses = {}
            _pool_retry_at = {}

        drv._native = _FakeNative()

        def fail_pool_b(_native):
            err = AppServerTimeout("slow read pool b", request_id=42)
            err.timeout_stage = "read"
            err.rpc_method = "thread/read"
            err.gx_live_read_timeout = True
            err.gx_live_read_client = cli_b
            raise err

        def fail_pool_a(_native):
            err = AppServerTimeout("slow read pool a", request_id=42)
            err.timeout_stage = "read"
            err.rpc_method = "thread/turns/list"
            err.gx_live_read_timeout = True
            err.gx_live_read_client = cli_a
            raise err

        self.assertIs(drv._native_call("usage", "thr-b", fail_pool_b), driver_mod._DEFERRED)
        self.assertIs(drv._native_call("usage", "thr-a", fail_pool_a), driver_mod._DEFERRED)
        # Pool B's untracked (pool_b, 42) IS retired; Pool A's tracked (pool_a, 42) is NOT retired.
        self.assertEqual(cli_b.retired, [42])
        self.assertEqual(cli_a.retired, [])

    def test_reconcile_costs_skips_already_settled_estimated_historical_threads(self):
        f = test_p0_meter_recovery.TurnMeterTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        turn = f.start()
        f.db.execute(
            "INSERT INTO p0_roots(root_key,thread_id,run_id,cwd,role,model,effort,brief) "
            "VALUES('rk','root',?,'/rk','reviewer','model','high','review')",
            (f.run,),
        )
        f.db.execute(
            "INSERT INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at,goal_checked_at) "
            "VALUES('root',?,'submit','GX_ACCEPTED','2026-01-01','2026-01-01')",
            (turn,),
        )
        f.db.execute(
            "UPDATE runs SET inputs_json=json_set(inputs_json,'$.inputs.p0_spec.metering.grace_seconds',0) WHERE run_id=?",
            (f.run,),
        )
        f.peer.turns[0]["status"] = "interrupted"
        f.delivery.observe("turn/completed", {"threadId": "root", "turn": f.peer.turns[0]})
        metering.maintain(f.db, f.run)
        ticket = metering.inspect(f.db, f.run)["turns"][0]
        self.assertEqual((ticket["budget_status"], ticket["confidence"]), ("SETTLED", "ESTIMATED"))

        drv = driver_mod.Driver(f.db, f.directory, f.run)
        scanned = []

        class _FakeNative:
            loaded = set()
            clients = {}
            _pool_losses = {}
            _pool_retry_at = {}

            def reconcile_meter(self, thread_id):
                scanned.append(thread_id)

        drv._native = _FakeNative()
        drv.reconcile_costs(refresh=True)
        self.assertEqual(scanned, [])
        # Confidence stays honestly ESTIMATED (never upgraded without provider confirmation).
        self.assertEqual(metering.inspect(f.db, f.run)["turns"][0]["confidence"], "ESTIMATED")


class ProvisionalMeterAdmissionTests(unittest.TestCase):
    def test_elapsed_terminal_hold_settles_once_in_reserve_and_waits_prepare_delivery(self):
        f = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.addCleanup(clock.reset)
        f.roots.token_budget = 20
        f.db.execute(
            "UPDATE runs SET inputs_json=json_set(inputs_json,'$.inputs.p0_spec.metering.grace_seconds',3) WHERE run_id=?",
            (f.run,),
        )
        turn = f.roots.dispatch(f.task)["turn_id"]
        f.roots.delivery.observe("turn/started", {"threadId": f.thread, "turn": {"id": turn}})
        f.roots.delivery.observe(
            "rawResponse/completed",
            {"threadId": f.thread, "turnId": turn, "responseId": "r1", "usage": {"totalTokens": 12}},
        )
        f.peer.turns[0]["status"] = "interrupted"
        f.roots.delivery.observe("turn/completed", {"threadId": f.thread, "turn": f.peer.turns[0]})
        # Before grace_seconds (3s), admission still holds cleanly.
        with self.assertRaises(HoldActive) as pre:
            f.roots.delivery.deliver(f.thread, "next", event_id="next-1")
        self.assertEqual(pre.exception.details["reason"], "native_usage_pending")

        # Once grace has elapsed, even without calling maintain() and even with an expired lease,
        # waits.prepare_delivery + _reserve settle once as ESTIMATED and proceed immediately.
        f.over_lease()
        res = f.roots.delivery.deliver(f.thread, "next", event_id="next-2")
        self.assertIsNotNone(res["turn_id"])
        turns = metering.inspect(f.db, f.run)["turns"]
        self.assertEqual((turns[0]["budget_status"], turns[0]["confidence"]), ("SETTLED", "ESTIMATED"))
        self.assertEqual(f.db.execute("SELECT count(*) FROM events WHERE kind='budget.settled'").fetchone()[0], 1)

    def test_estimated_parent_recovers_lost_child_completion_and_clears_matching_child_turn_only(self):
        """Codex Final R02 BLOCK #2 regression: when a parent settles provisionally as ESTIMATED while
        a verified child's turn/completed notification was lost, driver.reconcile_costs(refresh=True)
        polls child history via thread/read, marks terminal=1, clears matching _child_turns (preserving
        any newer child turn ID), so PAUSED shutdown exits cleanly."""
        f = test_p0_wait_leases.WaitLeases()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.addCleanup(clock.reset)
        f.roots.token_budget = 20
        f.db.execute(
            "UPDATE runs SET inputs_json=json_set(inputs_json,'$.inputs.p0_spec.metering.grace_seconds',3) WHERE run_id=?",
            (f.run,),
        )
        parent_turn = f.roots.dispatch(f.task)["turn_id"]
        f.roots.delivery.observe("turn/started", {"threadId": f.thread, "turn": {"id": parent_turn}})
        f.roots.delivery.observe(
            "rawResponse/completed",
            {"threadId": f.thread, "turnId": parent_turn, "responseId": "r-p", "usage": {"totalTokens": 10}},
        )
        child_id, child_turn = "child-lost-1", "ct-lost-1"
        with store.transaction(f.db):
            f.db.execute(
                "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn) "
                "VALUES(?,?,?,?,?,1,0)",
                (child_id, f.run, f.thread, f.thread, parent_turn),
            )
            f.db.execute(
                "INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens,total_tokens,terminal,children_known) "
                "VALUES(?,?,?,0,5,0,1)",
                (child_id, child_turn, parent_turn),
            )
        f.roots._child_turns[child_id] = child_turn
        f.peer.turns[0]["status"] = "interrupted"
        f.roots.delivery.observe("turn/completed", {"threadId": f.thread, "turn": f.peer.turns[0]})
        # Advance past grace_seconds so parent settles provisionally as ESTIMATED while child is still terminal=0.
        f.over_lease()
        metering.maintain(f.db, f.run)
        t_row = metering.inspect(f.db, f.run)["turns"][0]
        self.assertEqual((t_row["budget_status"], t_row["confidence"]), ("SETTLED", "ESTIMATED"))
        self.assertTrue(f.roots.has_pending_children())

        # Peer history now reports the child turn completed (simulating lost turn/completed notification).
        read_calls = []
        orig_request = f.roots._request

        def fake_request(method, params, **kw):
            if method == "thread/read" and params.get("threadId") == child_id:
                read_calls.append(child_id)
                return {
                    "thread": {
                        "id": child_id,
                        "parentThreadId": f.thread,
                        "sessionId": f.thread,
                        "source": {"subAgent": {"thread_spawn": {"parent_thread_id": f.thread, "depth": 1}}},
                        "turns": [
                            {
                                "id": child_turn,
                                "rootTurnId": parent_turn,
                                "status": "completed",
                                "completedAt": 1734912000,
                                "itemsView": "full",
                                "items": [],
                            }
                        ],
                    }
                }
            return orig_request(method, params, **kw)

        f.roots._request = fake_request
        f.roots.loaded.add(f.thread)
        drv = driver_mod.Driver(f.db, f.directory, f.run)
        drv.offline = False
        drv._native = f.roots
        drv.reconcile_costs(refresh=True)
        self.assertEqual(read_calls, [child_id])
        self.assertFalse(f.roots.has_pending_children())
        self.assertNotIn(child_id, f.roots._child_turns)

        # Control: if _child_turns holds a NEWER turn ID, settling an older turn MUST preserve it.
        with store.transaction(f.db):
            f.db.execute("UPDATE p0_native_child_usage SET terminal=0 WHERE child_id=? AND turn_id=?", (child_id, child_turn))
        f.roots._child_turns[child_id] = "ct-newer-2"
        f.roots.delivery.verify_descendants(requested={child_id})
        self.assertEqual(f.roots._child_turns.get(child_id), "ct-newer-2")


class ChildTurnPreVerificationTests(unittest.TestCase):
    def test_child_turn_started_without_root_turn_id_after_metadata_verified_avoids_vnc_burst(self):
        with tempfile.TemporaryDirectory() as td:
            tc = test_step19_phase7_lifecycle.Step19Phase7LifecycleTests("test_04_pause_resume_callbacks_12_burst_error_release_and_unverified_control")
            with tc._open_study(Path(td)) as s:
                tr = test_step19_phase7_lifecycle._MemoryTransport()
                child_id, ct = "child-late-turn", "ct-late-1"
                ref = s.materials[0]
                tool_replies = []
                client = AppServerClient(
                    transport=tr,
                    on_notification=lambda received: s.roots._observe(received),
                    on_server_request=lambda received: s.roots._callback(received),
                    default_timeout=2.0,
                )
                client.start()
                s.roots.client = client
                s.roots.clients = {}

                def responder(msg):
                    if "id" in msg and "method" not in msg:
                        tool_replies.append(msg)
                        return
                    m = msg.get("method")
                    if m == "thread/read":
                        tr.push({"id": msg["id"], "result": {"thread": {
                            "id": child_id, "parentThreadId": s.lead.thread, "sessionId": s.lead.thread,
                            "status": {"type": "active"},
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": s.lead.thread, "depth": 1}}},
                            "turns": [],
                        }}})
                    elif m == "thread/turns/list":
                        tr.push({"id": msg["id"], "result": {"data": [
                            {"id": ct, "rootTurnId": s.lead.turn, "status": "inProgress"}
                        ]}})

                tr.on_write = responder
                # Phase A: spawn arrives and verifies metadata_verified=1 BEFORE child turn/started.
                tr.push({"method": "item/completed", "params": {"threadId": s.lead.thread, "turnId": s.lead.turn, "item": {
                    "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "completed",
                    "senderThreadId": s.lead.thread, "receiverThreadIds": [child_id], "id": "sp-late",
                }}})
                self.assertTrue(s.roots.poll(seconds=0.05))
                meter = s.roots._child_meter(child_id)
                self.assertEqual(meter["metadata_verified"], 1)

                # Phase B: child turn/started arrives WITHOUT rootTurnId, immediately followed by 8 gx_read_artifact calls!
                tr.push({"method": "turn/started", "params": {"threadId": child_id, "turn": {"id": ct}}})
                for i in range(8):
                    tr.push({"id": f"late-cb-{i}", "method": "item/tool/call", "params": {
                        "threadId": child_id, "turnId": ct, "callId": f"late-read-{i}",
                        "tool": "gx_read_artifact", "arguments": {"ref": ref},
                    }})
                self.assertTrue(s.roots.poll(seconds=0.05))
                self.assertFalse(client.callbacks_paused)
                self.assertEqual(len(tool_replies), 8)
                self.assertTrue(all(r["result"].get("success") is True for r in tool_replies), tool_replies[:2])


if __name__ == "__main__":
    unittest.main()
