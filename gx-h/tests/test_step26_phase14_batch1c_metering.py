"""Phase 14 Batch 1c (1A) metering conservation, fault injection, and R04 10-case acceptance matrix."""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gx_core import budgets
from gx_core.domain import clock
from gx_core.errors import HoldActive
from gx_core.p0 import meter_limits, metering, schema as p0_schema
from gx_core.p0.root_delivery import RootDelivery
from gx_core.persistence import records, store
from tests import test_p0_meter_recovery as fixtures


class Phase14Batch1cMeteringTests(unittest.TestCase):
    def setUp(self):
        self.fx = f = fixtures.TurnMeterTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(clock.reset)
        self.db, self.run = f.db, f.run
        # Raise budget limit for multi-turn real-scale replay tests when needed
        self.db.execute(
            "INSERT OR IGNORE INTO p0_roots(root_key,thread_id,run_id,cwd,role,model,effort,brief) "
            "VALUES('rk-root','root',?,'/rk','planner','m','max','b')",
            (self.run,),
        )

    def _set_budget_limit(self, tokens, api_calls=20):
        self.db.execute(
            "UPDATE budgets SET limits_json=? WHERE budget_ref=?",
            (json.dumps({"tokens": tokens, "api_calls": api_calls}), self.fx.budget),
        )

    def _live_suppressed_terminal_turn(self, event_id, call_id, responses, snapshot_total, *, record_suppressed=True, record_cancel=True):
        """Drive one root turn ending in live suppressed GX_ACCEPTED FINAL_TOOLS cancellation + interrupted."""
        f = self.fx
        turn = f.delivery.deliver("root", f"msg-{event_id}", event_id=event_id)["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": turn}})
        self.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) "
            "VALUES('root',?,?,'GX_ACCEPTED',?)",
            (turn, call_id, clock.now_iso()),
        )
        for idx, (rid, tok) in enumerate(responses):
            if idx == len(responses) - 1:
                f.delivery.observe("rawResponseItem/completed", {
                    "threadId": "root", "turnId": turn,
                    "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": call_id},
                })
            f.raw(turn, rid, tok)
            if idx < len(responses) - 1 and snapshot_total is not None:
                # Intermediate cumulative sample
                pass
        if snapshot_total is not None:
            f.sample(turn, snapshot_total)
        if record_suppressed:
            f.delivery.record_live_suppressed_terminal("root", turn, call_id)
        if record_cancel:
            f.delivery.observe("item/completed", {
                "threadId": "root", "turnId": turn,
                "item": {
                    "type": "dynamicToolCall", "id": call_id, "namespace": "gx",
                    "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": [],
                },
            })
        f.peer.turns[-1]["status"] = "interrupted"
        f.delivery.observe("turn/completed", {"threadId": "root", "turn": f.peer.turns[-1]})
        return turn

    def test_01_7c59b6_four_turns_exact_endpoints_and_zero_underbilling(self):
        self._set_budget_limit(10_000_000, api_calls=10)
        # T1: prior=0, r1=121736, r2=47026 (meas=168762), obs=121736 -> E1=168762
        self._live_suppressed_terminal_turn("t1", "c1", [("r1a", 121736), ("r1b", 47026)], 121736)
        # T2: prior=168762, meas=379427, obs=548189 (exact closure!) -> E2=548189
        self._live_suppressed_terminal_turn("t2", "c2", [("r2a", 379427)], 548189)
        # T3: prior=548189, r1=955632, r2=111437 (meas=1067069), obs=1503821 -> E3=1615258
        self._live_suppressed_terminal_turn("t3", "c3", [("r3a", 955632), ("r3b", 111437)], 1503821)
        # T4: prior=1615258, r1=546948, r2=139689 (meas=686637), obs=2162206 (exact prefix 1615258+546948) -> E4=2301895
        self._live_suppressed_terminal_turn("t4", "c4", [("r4a", 546948), ("r4b", 139689)], 2162206)

        status = metering.inspect(self.db, self.run)
        self.assertEqual([t["confidence"] for t in status["turns"]], ["PROVIDER_CONFIRMED"] * 4)
        self.assertEqual([t["settled_tokens"] for t in status["turns"]], [168762, 379427, 1067069, 686637])
        self.assertEqual(status["adjustments"], [])
        self.assertEqual(budgets.state(self.db, self.fx.budget)["spent"]["tokens"], 2301895)
        rows = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence").fetchall()
        endpoints = [metering.turn_root_endpoint(self.db, r) for r in rows]
        self.assertEqual(endpoints, [168762, 548189, 1615258, 2301895])
        # Raw total_tokens preserved untouched (never overwritten with derived endpoints!)
        self.assertEqual([r["total_tokens"] for r in rows], [121736, 548189, 1503821, 2162206])

    def test_02_e06c98_six_turns_four_lags_closure_then_relag(self):
        self._set_budget_limit(10_000_000, api_calls=10)
        # T1..T4 lag by 52170, 75887, 94380, 123457; T5 catches up to 2421034; T6 re-lags by 177616 to E6=2942892
        self._live_suppressed_terminal_turn("e1", "c1", [("e1a", 212506), ("e1b", 52170)], 212506)
        self._live_suppressed_terminal_turn("e2", "c2", [("e2a", 300000), ("e2b", 75887)], 264676 + 300000)
        self._live_suppressed_terminal_turn("e3", "c3", [("e3a", 400000), ("e3b", 94380)], 640563 + 400000)
        self._live_suppressed_terminal_turn("e4", "c4", [("e4a", 286343), ("e4b", 123457)], 1134943 + 286343)
        # Verify E4 == 1544743
        r4 = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertEqual(metering.turn_root_endpoint(self.db, r4), 1544743)
        # T5: +876291 -> exact closure at 2421034
        self._live_suppressed_terminal_turn("e5", "c5", [("e5a", 876291)], 2421034)
        # T6: +521858 -> E6=2942892, raw obs=2765276 (re-lag by 177616!)
        self._live_suppressed_terminal_turn("e6", "c6", [("e6a", 344242), ("e6b", 177616)], 2765276)
        rows = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence").fetchall()
        self.assertEqual(metering.turn_root_endpoint(self.db, rows[-2]), 2421034)
        self.assertEqual(metering.turn_root_endpoint(self.db, rows[-1]), 2942892)
        self.assertEqual(budgets.state(self.db, self.fx.budget)["spent"]["tokens"], 2942892)

    def test_03_child_usage_counted_once_never_inflates_root_endpoint_and_awaiting_child_blocks_fast_confirm(self):
        self._set_budget_limit(1000, api_calls=5)
        f = self.fx
        turn = f.delivery.deliver("root", "with-child", event_id="c_t1")["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": turn}})
        f.delivery.observe_descendant("item/completed", {
            "threadId": "root", "turnId": turn,
            "item": {"type": "subAgentActivity", "kind": "started", "agentThreadId": "child-1"},
        })
        self.db.execute("UPDATE p0_native_child_meters SET metadata_verified=1 WHERE child_id='child-1'")
        f.delivery.observe_descendant("turn/started", {"threadId": "child-1", "turn": {"id": "ct-1", "rootTurnId": turn}})
        f.delivery.observe_descendant("rawResponse/completed", {"threadId": "child-1", "turnId": "ct-1", "responseId": "cr1", "usage": {"totalTokens": 50}})
        f.delivery.observe_descendant("thread/tokenUsage/updated", {"threadId": "child-1", "turnId": "ct-1", "tokenUsage": {"total": {"totalTokens": 50}}})
        # Child NOT yet terminal -> Rule 1 MUST stay HELD, while child's 50 enters prefix_receipt_floor
        self.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) VALUES('root',?,'cc1','GX_ACCEPTED',?)",
            (turn, clock.now_iso()),
        )
        f.raw(turn, "rr1", 21)
        f.sample(turn, 21)
        f.delivery.observe("rawResponseItem/completed", {
            "threadId": "root", "turnId": turn,
            "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": "cc1"},
        })
        f.raw(turn, "rr2", 14)
        f.delivery.record_live_suppressed_terminal("root", turn, "cc1")
        f.delivery.observe("item/completed", {
            "threadId": "root", "turnId": turn,
            "item": {"type": "dynamicToolCall", "id": "cc1", "namespace": "gx", "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": []},
        })
        f.peer.turns[-1]["status"] = "interrupted"
        f.delivery.observe("turn/completed", {"threadId": "root", "turn": f.peer.turns[-1]})
        self.assertEqual(metering.inspect(self.db, self.run)["turns"][0]["budget_status"], "HELD")
        self.assertEqual(metering.prefix_receipt_floor(self.db, "root"), 85)  # 35 root + 50 child

        # Now complete child turn -> still needs live_call settle, confirms root(35)+child(50)=85, root E_1=35 (NOT 85!)
        f.delivery.observe_descendant("turn/completed", {"threadId": "child-1", "turn": {"id": "ct-1", "status": "completed"}})
        f.delivery._settle("root", turn, live_terminal_call="cc1")
        row = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root'").fetchone()
        self.assertEqual(row["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(row["settled_tokens"], 85)
        self.assertEqual(metering.turn_root_endpoint(self.db, row), 35)  # strictly root-only!

    def test_04_non_prefix_empty_excess_and_unsuppressed_stay_held(self):
        # 21 + 14 against non-prefix snapshot 25 MUST stay HELD
        self._live_suppressed_terminal_turn("np1", "c_np", [("r1", 21), ("r2", 14)], 25)
        self.assertEqual(metering.inspect(self.db, self.run)["turns"][0]["budget_status"], "HELD")

        # Empty snapshot (None) MUST stay HELD
        f2 = fixtures.TurnMeterTests()
        f2.setUp(); self.addCleanup(f2.doCleanups)
        f2.db.execute("INSERT OR IGNORE INTO p0_roots(root_key,thread_id,run_id,cwd,role,model,effort,brief) VALUES('rk','root',?,'/rk','planner','m','max','b')", (f2.run,))
        self.fx, self.db, self.run = f2, f2.db, f2.run
        self._live_suppressed_terminal_turn("np2", "c_none", [("r1", 21), ("r2", 14)], None)
        self.assertEqual(metering.inspect(self.db, self.run)["turns"][0]["budget_status"], "HELD")

        # Missing live suppressed witness (e.g. cold replay / advisory return) MUST stay HELD even with prefix 21
        f3 = fixtures.TurnMeterTests()
        f3.setUp(); self.addCleanup(f3.doCleanups)
        f3.db.execute("INSERT OR IGNORE INTO p0_roots(root_key,thread_id,run_id,cwd,role,model,effort,brief) VALUES('rk','root',?,'/rk','planner','m','max','b')", (f3.run,))
        self.fx, self.db, self.run = f3, f3.db, f3.run
        self._live_suppressed_terminal_turn("np3", "c_nosup", [("r1", 21), ("r2", 14)], 21, record_suppressed=False)
        self.assertEqual(metering.inspect(self.db, self.run)["turns"][0]["budget_status"], "HELD")

    def test_05_partial_replay_cannot_overwrite_confirmed_measured_tokens(self):
        f = self.fx
        t1 = f.start()
        f.raw(t1, "r1", 11)
        f.raw(t1, "r2", 24)
        f.sample(t1, 35)
        f.complete()
        self.assertEqual(metering.inspect(self.db, self.run)["turns"][0]["measured_tokens"], 35)

        # Replay partial turn/started + first response 11 + turn/completed
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t1}})
        f.raw(t1, "r1", 11)
        f.complete()
        row = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (t1,)).fetchone()
        self.assertEqual(row["measured_tokens"], 35)
        self.assertEqual(metering.turn_root_endpoint(self.db, row), 35)

    def test_06_cross_turn_late_watermark_turn_before_thread_guard(self):
        self._set_budget_limit(1000, api_calls=5)
        # T1 confirms via Rule 1 with raw_total=21, E_1=35
        t1 = self._live_suppressed_terminal_turn("w1", "cw1", [("r1", 21), ("r2", 14)], 21)
        # T2 confirms with exact cumulative 42 (meas=7, prior=35, obs=42)
        t2 = self._live_suppressed_terminal_turn("w2", "cw2", [("r3", 7)], 42)
        self.assertEqual(self.db.execute("SELECT observed_total, anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[:], (42, None))

        # 1) Legitimate late T1 catch-up to 35 AFTER thread already reached 42 -> advances T1 raw total to 35, keeps thread=42, ZERO anomaly!
        self.fx.sample(t1, 35)
        self.assertEqual(self.db.execute("SELECT total_tokens FROM p0_root_turn_usage WHERE thread_id='root' AND turn_id=?", (t1,)).fetchone()[0], 35)
        self.assertEqual(self.db.execute("SELECT observed_total, anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[:], (42, None))
        self.assertEqual(budgets.state(self.db, self.fx.budget)["spent"]["tokens"], 42)

        # 2) T1 overshoot to 42 (equal to thread watermark!) MUST STILL flag anomaly_total=42!
        self.fx.sample(t1, 42)
        self.assertEqual(self.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0], 42)

        # 3) T1 overshoot to 36 (below thread watermark 42, above E_1=35!) MUST flag anomaly_total=36!
        self.fx.sample(t1, 36)
        self.assertEqual(self.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0], 36)

        # 4) Same-turn regression 35 -> 31 MUST flag anomaly_total=31!
        self.fx.sample(t1, 31)
        self.assertEqual(self.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0], 31)

    def test_07_post_refund_late_receipt_70_to_76_both_orders_preserve_risk_floor(self):
        for order in ("t2_first", "t1_first"):
            with self.subTest(order=order):
                f = fixtures.TurnMeterTests()
                f.setUp(); self.addCleanup(f.doCleanups)
                clock.reset()
                db, run = f.db, f.run
                # T1: raw 35 + unknown, cumulative 35 -> estimated 100
                t1 = f.start()
                f.raw(t1, "ok1", 35)
                f.sample(t1, 35)
                f.raw(t1, "unk1", None)
                f.complete()
                clock.advance(31)
                metering.maintain(db, run)
                # T2: new connection, only cumulative 70 -> estimated 100 -> checkpoint reconciles total paid to 70
                f.delivery = RootDelivery(f.peer)
                t2 = f.delivery.deliver("root", "continue", event_id="t2")["turn_id"]
                f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t2}})
                f.sample(t2, 70)
                f.complete()
                clock.advance(31)
                metering.maintain(db, run)
                self.assertEqual(budgets.state(db, f.budget)["spent"]["tokens"], 70)

                if order == "t2_first":
                    f.raw(t2, "late2", 20)
                    f.raw(t1, "unk1", 21)
                    f.sample(t1, 56)
                else:
                    f.raw(t1, "unk1", 21)
                    f.sample(t1, 56)
                    f.raw(t2, "late2", 20)

                # Before cumulative 76 arrives: verified floor=76, net paid=70 -> MUST hold risk=6, available <= 224!
                self.assertEqual(metering.prefix_receipt_floor(db, "root"), 76)
                scope = next(meter_limits.scopes(db, run, f.budget))
                self.assertGreaterEqual(scope["committed_tokens"], 76)
                self.assertLessEqual(scope["available_tokens"], 224)
                self.assertEqual(scope["unfunded_closed_thread_tokens"], 6)

                # After cumulative 76 arrives TWICE: net paid becomes 76, risk clears to 0, available stays 224!
                f.sample(t2, 76)
                f.sample(t2, 76)
                self.assertEqual(budgets.state(db, f.budget)["spent"]["tokens"], 76)
                scope_after = next(meter_limits.scopes(db, run, f.budget))
                self.assertEqual(scope_after["unfunded_closed_thread_tokens"], 0)
                self.assertEqual(scope_after["available_tokens"], 224)

    def test_08_reconcile_never_refunds_below_verified_receipt_floor(self):
        self._set_budget_limit(10_000_000, api_calls=10)
        f = self.fx
        # T1: raw 168762, lagging obs 121736, estimated at 100 (force grant=200000 via budget or let floor protect)
        t1 = f.start()
        f.raw(t1, "a", 121736)
        f.sample(t1, 121736)
        f.raw(t1, "b", 47026)
        f.complete()
        clock.advance(31)
        metering.maintain(self.db, self.run)
        # Paid is max(grant=100, lower=168762) = 168762
        self.assertEqual(budgets.state(self.db, f.budget)["spent"]["tokens"], 168762)
        # Late stale cumulative 121736 (< floor 168762) MUST NOT refund below 168762!
        f.sample(t1, 121736)
        self.assertEqual(budgets.state(self.db, f.budget)["spent"]["tokens"], 168762)
        self.assertEqual(metering.inspect(self.db, self.run)["adjustments"], [])

    def test_09_schema_double_install_and_rollback_switch_preserve_frozen_endpoint(self):
        self._set_budget_limit(1000, api_calls=5)
        self._live_suppressed_terminal_turn("s1", "cs1", [("r1", 11), ("r2", 24)], 11)
        # Double schema.install MUST succeed without touching migration checksums or altering rows
        p0_schema.install(self.db)
        p0_schema.install(self.db)
        row = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root'").fetchone()
        self.assertEqual((row["total_tokens"], row["measured_tokens"], row["confidence"]), (11, 35, "PROVIDER_CONFIRMED"))
        self.assertEqual(metering.turn_root_endpoint(self.db, row), 35)

        # Rollback switch: disabling live_terminal_confirm_enabled stops new fast-confirms
        # while STILL reading frozen E_1=35 as next turn's prior_tokens!
        self.fx.delivery.live_terminal_confirm_enabled = False
        t2 = self._live_suppressed_terminal_turn("s2", "cs2", [("r3", 10), ("r4", 5)], 45)
        rows = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence").fetchall()
        self.assertEqual(rows[1]["prior_tokens"], 35)  # frozen endpoint preserved on rollback!
        self.assertEqual(rows[1]["budget_status"], "HELD")  # new fast-confirm disabled!


if __name__ == "__main__":
    unittest.main()
