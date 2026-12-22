"""Phase 14 Batch 1c (1A) metering conservation, fault injection, and R04 10-case acceptance matrix."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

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
        """Exact Phase 13 frozen DB e06c98 6-turn replay (verbatim sum_resps, last_resp, cumulative totals)."""
        self._set_budget_limit(10_000_000, api_calls=10)
        # Verbatim e06c98 sequence from frozen Phase 13 DB (01a29be1-82af-7c71-9bb8-56b1f6e06c98):
        # T1: sum=264676, last=52170, obs=212506 -> E1=264676
        # T2: sum=500229, last=75887, obs=689018 -> E2=764905
        # T3: sum=186960, last=94380, obs=857485 -> E3=951865
        # T4: sum=592878, last=123457, obs=1421286 -> E4=1544743
        # T5: sum=876291, last=149271, obs=2421034 -> E5=2421034 (zero lag closure!)
        # T6: sum=521858, last=177616, obs=2765276 -> E6=2942892 (re-lag by 177616!)
        self._live_suppressed_terminal_turn("e1", "c1", [("e1a", 212506), ("e1b", 52170)], 212506)
        self._live_suppressed_terminal_turn("e2", "c2", [("e2a", 424342), ("e2b", 75887)], 689018)
        self._live_suppressed_terminal_turn("e3", "c3", [("e3a", 92580), ("e3b", 94380)], 857485)
        self._live_suppressed_terminal_turn("e4", "c4", [("e4a", 469421), ("e4b", 123457)], 1421286)
        r4 = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertEqual(metering.turn_root_endpoint(self.db, r4), 1544743)
        self._live_suppressed_terminal_turn("e5", "c5", [("e5a", 727020), ("e5b", 149271)], 2421034)
        self._live_suppressed_terminal_turn("e6", "c6", [("e6a", 344242), ("e6b", 177616)], 2765276)
        rows = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence").fetchall()
        self.assertEqual([r["confidence"] for r in rows], ["PROVIDER_CONFIRMED"] * 6)
        self.assertEqual(
            [metering.turn_root_endpoint(self.db, r) for r in rows],
            [264676, 764905, 951865, 1544743, 2421034, 2942892],
        )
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

        # Now complete child turn via REAL observe_descendant callback ONLY (no manual _settle / live_terminal_call!):
        # automatically confirms root(35)+child(50)=85 while keeping root E_1=35 (NOT 85!)
        f.delivery.observe_descendant("turn/completed", {"threadId": "child-1", "turn": {"id": "ct-1", "status": "completed"}})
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

        # Deployment-level rollback switch via env var GX_P0_LIVE_TERMINAL_CONFIRM=0:
        # fresh RootDelivery disables new fast-confirms while STILL reading frozen E_1=35 as next prior_tokens!
        with mock.patch.dict(os.environ, {"GX_P0_LIVE_TERMINAL_CONFIRM": "0"}):
            self.fx.delivery = RootDelivery(self.fx.peer)
            self.assertFalse(self.fx.delivery.live_terminal_confirm_enabled)
            self._live_suppressed_terminal_turn("s2", "cs2", [("r3", 10), ("r4", 5)], 45)
        rows = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' ORDER BY sequence").fetchall()
        self.assertEqual(rows[1]["prior_tokens"], 35)  # frozen endpoint preserved on rollback!
        self.assertEqual(rows[1]["budget_status"], "HELD")  # new fast-confirm disabled!

    def test_10_confirmed_endpoint_does_not_regress_after_later_unreserved_activity(self):
        """Codex R01 C1: later unreserved activity cannot regress already-frozen historical E_1=35 back to 21."""
        self._set_budget_limit(1000, api_calls=5)
        f = self.fx
        t1 = self._live_suppressed_terminal_turn("u1", "cu1", [("r1", 21), ("r2", 14)], 21)
        r1 = self.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (t1,)).fetchone()
        self.assertEqual(metering.turn_root_endpoint(self.db, r1), 35)

        # Later unreserved host activity arrives on an unknown turn
        f.raw("host", "unknown", 5)
        self.assertEqual(metering.turn_root_endpoint(self.db, r1), 35)

        # Legitimate catch-up cumulative 35 for t1 must NOT raise anomaly_total=35
        f.sample(t1, 35)
        self.assertIsNone(self.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT total_tokens FROM p0_root_turn_usage WHERE thread_id='root' AND turn_id=?", (t1,)).fetchone()[0], 35)

        # Next reserved delivery still receives frozen prior_tokens=35 (never regressed to 21!)
        t2 = f.delivery.deliver("root", "next-turn", event_id="u2")["turn_id"]
        r2 = self.db.execute("SELECT prior_tokens FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (t2,)).fetchone()
        self.assertEqual(r2["prior_tokens"], 35)

    def test_11_disconnect_clears_live_witnesses_and_attached_replay_cannot_fast_confirm(self):
        """Codex R01 C2: disconnect clears live pool witnesses; attached full/interrupted history MUST stay HELD."""
        from gx_core.p0.roots import Roots

        self._set_budget_limit(1000, api_calls=5)
        f = self.fx
        # Add pool_for_thread shim on peer so forget_pool works identically to Roots
        f.peer.pool_for_thread = lambda tid: "oauth"
        turn = f.delivery.deliver("root", "disc-turn", event_id="d1")["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": turn}})
        self.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) VALUES('root',?,'cd1','GX_ACCEPTED',?)",
            (turn, clock.now_iso()),
        )
        f.raw(turn, "dr1", 21)
        f.sample(turn, 21)
        f.delivery.observe("rawResponseItem/completed", {
            "threadId": "root", "turnId": turn,
            "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": "cd1"},
        })
        f.raw(turn, "dr2", 14)
        f.delivery.record_live_suppressed_terminal("root", turn, "cd1")
        f.delivery.observe("item/completed", {
            "threadId": "root", "turnId": turn,
            "item": {"type": "dynamicToolCall", "id": "cd1", "namespace": "gx", "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": []},
        })
        # Truncate live turn/completed -> simulate pool disconnect via Roots._forget_pool_state!
        roots_stub = object.__new__(Roots)
        roots_stub.loaded = {"root"}
        roots_stub.active_turns = {"root": turn}
        roots_stub._child_turns = {}
        roots_stub._meter_only = set()
        roots_stub.terminal_products = None
        roots_stub.heartbeats = mock.Mock(check_after={})
        roots_stub.delivery = f.delivery
        roots_stub.pool_for_thread = lambda tid: "oauth"
        roots_stub._forget_pool_state("oauth")

        # Reconnect and replay full/interrupted history via attached() -> MUST stay HELD (never fast-confirmed!)
        f.delivery.attached("root", {
            "id": "root",
            "turns": [{
                "id": turn,
                "status": "interrupted",
                "itemsView": "full",
                "items": [{
                    "type": "dynamicToolCall", "id": "cd1", "namespace": "gx",
                    "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": [],
                }],
            }],
        })
        row = f.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (turn,)).fetchone()
        self.assertEqual(row["budget_status"], "HELD")
        self.assertNotEqual(row["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(metering.prefix_receipt_floor(f.db, "root"), 35)

    def test_12_reserved_shortfall_and_independent_unreserved_receipt_sum_disjointly(self):
        """Codex R01 C3: reserved shortfall (6) and independent unreserved receipt (5) sum to risk >= 11 (avail <= 219)."""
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

        # Late receipts lift reserved floor to 76 (shortfall=6), PLUS independent unreserved turn receipt of 5!
        f.raw(t2, "late2", 20)
        f.raw(t1, "unk1", 21)
        f.sample(t1, 56)
        f.raw("host", "host-response", 5)

        self.assertEqual(metering.prefix_receipt_floor(db, "root"), 76)
        scope = next(meter_limits.scopes(db, run, f.budget))
        self.assertGreaterEqual(scope["unfunded_closed_thread_tokens"], 11)
        self.assertLessEqual(scope["available_tokens"], 219)

        # Cumulative 76 arriving TWICE MUST NOT pass unreserved 5 onto paid turns or shrink exposure below 11 (avail <= 219)!
        f.sample(t2, 76)
        f.sample(t2, 76)
        self.assertEqual(budgets.state(db, f.budget)["spent"]["tokens"], 70)
        scope_after = next(meter_limits.scopes(db, run, f.budget))
        self.assertGreaterEqual(scope_after["unfunded_closed_thread_tokens"], 11)
        self.assertLessEqual(scope_after["available_tokens"], 219)

        # Active-thread path uses the exact same disjoint lower-bound rule: a new HELD turn (100)
        # CANNOT absorb the closed shortfall (6) or independent unreserved receipt (5)!
        with store.transaction(db):
            db.execute(
                "UPDATE budgets SET limits_json=? WHERE budget_ref=?",
                (json.dumps({"api_calls": 5, "tokens": 300}), f.budget),
            )
        t3 = f.delivery.deliver("root", "next", event_id="t3")["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t3}})
        active_scope = next(meter_limits.scopes(db, run, f.budget))
        self.assertEqual(active_scope["reserved_tokens"], 100)
        self.assertEqual(active_scope["committed_tokens"], 181)
        self.assertEqual(active_scope["available_tokens"], 119)

        # Separate fixture: if cumulative 76 settles reserved shortfall BEFORE unreserved 5 arrives,
        # and cumulative 76 arrives twice again, spent stays 76 and unreserved 5 stays reserved (avail <= 219).
        f2 = fixtures.TurnMeterTests()
        f2.setUp(); self.addCleanup(f2.doCleanups)
        clock.reset()
        t1b = f2.start()
        f2.raw(t1b, "ok1", 35); f2.sample(t1b, 35); f2.raw(t1b, "unk1", None); f2.complete()
        clock.advance(31); metering.maintain(f2.db, f2.run)
        f2.delivery = RootDelivery(f2.peer)
        t2b = f2.delivery.deliver("root", "continue", event_id="t2b")["turn_id"]
        f2.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t2b}})
        f2.sample(t2b, 70); f2.complete(); clock.advance(31); metering.maintain(f2.db, f2.run)
        f2.raw(t2b, "late2", 20); f2.raw(t1b, "unk1", 21); f2.sample(t1b, 56)
        f2.sample(t2b, 76); f2.sample(t2b, 76)
        self.assertEqual(budgets.state(f2.db, f2.budget)["spent"]["tokens"], 76)
        f2.raw("host", "host-response", 5)
        f2.sample(t2b, 76); f2.sample(t2b, 76)
        s2 = next(meter_limits.scopes(f2.db, f2.run, f2.budget))
        self.assertEqual(budgets.state(f2.db, f2.budget)["spent"]["tokens"], 76)
        self.assertGreaterEqual(s2["unfunded_closed_thread_tokens"], 5)
        self.assertLessEqual(s2["available_tokens"], 219)

    def test_13_item_completed_after_turn_completed_order_invariant(self):
        """Live cycpep Turn 2 race: item/completed(cancelled) arriving AFTER live turn/completed still confirms."""
        self._set_budget_limit(10_000_000, api_calls=5)
        # Turn 1 confirms cleanly at E_1 = 242,862 (raw total 201,384)
        self._live_suppressed_terminal_turn("r1", "c_t1", [("a1", 201384), ("a2", 41478)], 201384)
        # Turn 2 on same thread: prior=242,862, resp1=49,201 (total=292,063), resp2=52,051 (total=101,252)
        f = self.fx
        t2 = f.delivery.deliver("root", "next", event_id="r2")["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t2}})
        f.raw(t2, "b1", 49201)
        f.sample(t2, 292063)
        f.delivery.observe("rawResponseItem/completed", {
            "threadId": "root", "turnId": t2,
            "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": "c_t2"},
        })
        f.raw(t2, "b2", 52051)
        f.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) "
            "VALUES('root',?,?,'GX_ACCEPTED','2026-12-22T00:00:00Z')",
            (t2, "c_t2"),
        )
        f.delivery.record_live_suppressed_terminal("root", t2, "c_t2")
        # Live turn/completed(interrupted) arrives BEFORE item/completed(failed)!
        f.delivery.observe("turn/completed", {"threadId": "root", "turn": {"id": t2, "status": "interrupted"}})
        mid = f.db.execute("SELECT budget_status FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (t2,)).fetchone()
        self.assertEqual(mid["budget_status"], "HELD")
        # Now live item/completed(cancelled) arrives milliseconds later on the SAME live connection
        cancel_item = {
            "type": "dynamicToolCall", "id": "c_t2", "namespace": "gx",
            "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": [],
        }
        f.delivery.observe_descendant("item/completed", {"threadId": "root", "turnId": t2, "item": cancel_item})
        f.delivery.observe("item/completed", {"threadId": "root", "turnId": t2, "item": cancel_item})
        row = f.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (t2,)).fetchone()
        self.assertEqual(row["budget_status"], "SETTLED")
        self.assertEqual(row["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(row["settled_tokens"], 101252)
        self.assertEqual(metering.turn_root_endpoint(f.db, row), 344114)
        outcome = f.db.execute(
            "SELECT outcome FROM p0_response_tools WHERE thread_id='root' AND turn_id=? AND source='MODEL' AND call_id='c_t2'",
            (t2,),
        ).fetchone()[0]
        self.assertEqual(outcome, "failed")

    def test_14_one_response_live_suppressed_turn_null_total_tokens_and_continuation(self):
        """Live cycpep v2 seq=18->19->20 pattern: 1-response suppressed turn emits NO thread/tokenUsage/updated."""
        self._set_budget_limit(20_000_000, api_calls=8)
        # Turn A (seq=18 shape): 2 responses (102527 + 103085 = 205612), cumulative only updated after resp1 (102527)
        tA = self._live_suppressed_terminal_turn("rA", "c_tA", [("a1", 102527), ("a2", 103085)], 102527)
        rowA = self.fx.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (tA,)).fetchone()
        self.assertEqual(rowA["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(metering.turn_root_endpoint(self.fx.db, rowA), 205612)

        # Turn B (seq=19 shape): 1 single response (119714) that immediately calls gx_decide_revision -> NO thread/tokenUsage/updated!
        f = self.fx
        tB = f.delivery.deliver("root", "cancel extras", event_id="rB")["turn_id"]
        f.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": tB}})
        f.delivery.observe("rawResponseItem/completed", {
            "threadId": "root", "turnId": tB,
            "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": "c_tB"},
        })
        f.raw(tB, "b1", 119714)
        f.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) "
            "VALUES('root',?,?,'GX_ACCEPTED','2026-12-22T00:00:00Z')",
            (tB, "c_tB"),
        )
        f.delivery.record_live_suppressed_terminal("root", tB, "c_tB")
        cancel_b = {
            "type": "dynamicToolCall", "id": "c_tB", "namespace": "gx",
            "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": [],
        }
        f.delivery.observe_descendant("item/completed", {"threadId": "root", "turnId": tB, "item": cancel_b})
        f.delivery.observe("item/completed", {"threadId": "root", "turnId": tB, "item": cancel_b})
        f.peer.turns[-1]["status"] = "interrupted"
        f.delivery.observe("turn/completed", {"threadId": "root", "turn": f.peer.turns[-1]})

        rowB = f.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (tB,)).fetchone()
        self.assertEqual(rowB["prior_tokens"], 205612)
        self.assertIsNone(rowB["total_tokens"])
        self.assertEqual(rowB["budget_status"], "SETTLED")
        self.assertEqual(rowB["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(rowB["settled_tokens"], 119714)
        self.assertEqual(metering.turn_root_endpoint(f.db, rowB), 325326)

        # Late out-of-range observe() checks on Turn B: < prior OR > E_B MUST flag anomaly; == E_B catches up cleanly
        metering.observe(f.db, f.run, "root", "root", tB, 200000)
        self.assertEqual(
            f.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0],
            200000,
        )
        with store.transaction(f.db):
            f.db.execute("UPDATE p0_meter_threads SET anomaly_total=NULL, anomaly_at=NULL WHERE thread_id='root'")
        metering.observe(f.db, f.run, "root", "root", tB, 325327)
        self.assertEqual(
            f.db.execute("SELECT anomaly_total FROM p0_meter_threads WHERE thread_id='root'").fetchone()[0],
            325327,
        )
        with store.transaction(f.db):
            f.db.execute("UPDATE p0_meter_threads SET anomaly_total=NULL, anomaly_at=NULL WHERE thread_id='root'")

        # Turn C (seq=20 shape): 5 responses (720507 total), cumulative updated through resp4 = 325326 + 574836 = 900162
        tC = self._live_suppressed_terminal_turn(
            "rC",
            "c_tC",
            [("c1", 141814), ("c2", 143100), ("c3", 144767), ("c4", 145155), ("c5", 145671)],
            900162,
        )
        rowC = f.db.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?", (tC,)).fetchone()
        self.assertEqual(rowC["prior_tokens"], 325326)
        self.assertEqual(rowC["budget_status"], "SETTLED")
        self.assertEqual(rowC["confidence"], "PROVIDER_CONFIRMED")
        self.assertEqual(rowC["settled_tokens"], 720507)
        self.assertEqual(metering.turn_root_endpoint(f.db, rowC), 1045833)
        self.assertEqual(budgets.state(f.db, f.budget)["spent"]["tokens"], 1045833)

        # Negative check: if thread observed_total > prior, a 1-response total_tokens=None turn MUST fail closed!
        f2 = fixtures.TurnMeterTests()
        f2.setUp(); self.addCleanup(f2.doCleanups)
        clock.reset()
        with store.transaction(f2.db):
            f2.db.execute(
                "INSERT OR IGNORE INTO p0_roots(root_key,thread_id,run_id,cwd,role,model,effort,brief) "
                "VALUES('rk-f2','root',?,'/rk','planner','m','max','b')",
                (f2.run,),
            )
            f2.db.execute(
                "UPDATE budgets SET limits_json=? WHERE budget_ref=?",
                (json.dumps({"api_calls": 5, "tokens": 20_000_000}), f2.budget),
            )
        t_bad = f2.delivery.deliver("root", "bad", event_id="rBad")["turn_id"]
        f2.delivery.observe("turn/started", {"threadId": "root", "turn": {"id": t_bad}})
        # Inject unseen cumulative usage above prior (0) on p0_meter_threads WITHOUT recording it on this turn
        metering.observe(f2.db, f2.run, "root", "root", "other-turn", 500)
        f2.delivery.observe("rawResponseItem/completed", {
            "threadId": "root", "turnId": t_bad,
            "item": {"type": "function_call", "namespace": "gx", "name": "gx_decide_revision", "call_id": "c_bad"},
        })
        f2.raw(t_bad, "x1", 100)
        f2.db.execute(
            "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) "
            "VALUES('root',?,?,'GX_ACCEPTED','2026-12-22T00:00:00Z')",
            (t_bad, "c_bad"),
        )
        f2.delivery.record_live_suppressed_terminal("root", t_bad, "c_bad")
        cancel_bad = {
            "type": "dynamicToolCall", "id": "c_bad", "namespace": "gx",
            "tool": "gx_decide_revision", "status": "failed", "success": False, "contentItems": [],
        }
        f2.delivery.observe("item/completed", {"threadId": "root", "turnId": t_bad, "item": cancel_bad})
        f2.delivery.observe("turn/completed", {"threadId": "root", "turn": {"id": t_bad, "status": "interrupted"}})
        bad_row = f2.db.execute(
            "SELECT budget_status, metering_reason FROM p0_meter_native_turns WHERE thread_id='root' AND turn_id=?",
            (t_bad,),
        ).fetchone()
        self.assertEqual(bad_row["budget_status"], "HELD")
        self.assertEqual(bad_row["metering_reason"], "missing cumulative usage for this turn")


if __name__ == "__main__":
    unittest.main()
