"""Phase 14 Batch 1b (1B+1C) tests: unified claim-time resume, menu guard, bounded drain & settle cap."""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from gx_core.domain import clock
from gx_core.p0 import module_hierarchy, schema as p0_schema
from gx_core.p0.roots import Roots
from gx_core.persistence import store


class Phase14Batch1bTests(unittest.TestCase):
    def _setup_db(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        p0_schema.install(conn)
        conn.execute("PRAGMA foreign_keys=OFF")
        return conn

    def test_resolve_module_continuation_works_on_attempt_1_without_interrupted_recovery(self):
        conn = self._setup_db()
        roots = object.__new__(Roots)
        roots.conn = conn
        roots.run_id = "gxr_1b"
        roots.mode = mock.Mock(decision_task=mock.Mock(return_value=True))
        task = {
            "task_id": "t_mod_2",
            "input_json": json.dumps({"brief": {"scope": "module:mod_1", "harness_policy": "v2"}}),
        }
        with mock.patch("gx_core.p0.harness_policy.active", return_value=True), mock.patch(
            "gx_core.p0.module_hierarchy.last_resumable_thread",
            return_value={"thread_id": "th_prev", "pool_id": "oauth", "root_key": "rk_1", "previous_task_id": "t_mod_1"},
        ):
            mc1 = roots._resolve_module_continuation(task, attempt=1, seat={"pool_id": "oauth"})
            self.assertEqual(mc1["resume_thread_id"], "th_prev")
            self.assertEqual(mc1["previous_task_id"], "t_mod_1")
            self.assertNotIn("interrupted_recovery", mc1)

            mc2 = roots._resolve_module_continuation(task, attempt=2, seat={"pool_id": "oauth"})
            self.assertTrue(mc2["interrupted_recovery"])

            # Respects fallback_used flag
            fb_task = {
                "task_id": "t_mod_2",
                "input_json": json.dumps({
                    "brief": {"scope": "module:mod_1", "harness_policy": "v2"},
                    "module_continuation": {"resume_thread_id": "th_prev", "fallback_used": True},
                }),
            }
            self.assertIsNone(roots._resolve_module_continuation(fb_task, attempt=1, seat={"pool_id": "oauth"}))

    def test_rebind_for_module_checks_frozen_menu_before_clearing_terminal(self):
        conn = self._setup_db()
        roots = object.__new__(Roots)
        roots.conn = conn
        roots.run_id = "gxr_1b"
        roots._binding = mock.Mock(return_value={
            "root_key": "rk_1", "task_id": "t_prev", "attempt": 1, "lease_id": None,
            "brief": "old", "tool_names_json": json.dumps(["gx_read_artifact", "gx_submit_module_report"]),
            "cwd": "/tmp", "state": "bound", "wait_job_id": None, "pool_id": "oauth",
        })
        roots._pool_for_row = mock.Mock(return_value="oauth")
        roots._clear_settled_terminal_for_resume = mock.Mock(return_value=(True, None))
        task = {
            "task_id": "t_next",
            "input_json": json.dumps({"brief": {"scope": "module:mod_1", "evidence_policy": "gx.evidence/6.2.4"}}),
        }
        with mock.patch("gx_core.p0.v62_modules.delivery_context", side_effect=lambda c, r, f, a: f), mock.patch(
            "gx_core.p0.v6_native.tool_specs",
            return_value=[{"name": "gx_read_artifact"}, {"name": "gx_submit_module_report"}, {"name": "gx_open_module"}],
        ):
            res = roots._rebind_for_module(
                task, "lease_2", 1,
                {"module_instance_id": "mod_1", "resume_thread_id": "th_1", "resume_pool_id": "oauth"},
            )
        self.assertIsNone(res)
        # Terminal row MUST NOT be cleared when frozen menu differs
        roots._clear_settled_terminal_for_resume.assert_not_called()

    def test_predecessor_thread_settling_matches_exact_turn_up_to_15s_and_never_waits_past_cap(self):
        conn = self._setup_db()
        now_dt = datetime.now(timezone.utc)
        rec_8s = (now_dt - timedelta(seconds=8.0)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        rec_16s = (now_dt - timedelta(seconds=16.0)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute(
            "INSERT INTO p0_roots(root_key, run_id, task_id, attempt, lease_id, thread_id, cwd, role, model, effort, brief, state, pool_id) "
            "VALUES('rk_1','gxr_1b','t_prev',1,'l_1','th_prev','/tmp','planner','m','max','b','bound','oauth')"
        )
        conn.execute(
            "INSERT INTO v6_decision_tasks(task_id, run_id, scope, context_ref, goal_version, visible_refs_json, event_key) "
            "VALUES('t_prev','gxr_1b','run','ctx_1',1,'[]','ev_1')"
        )
        conn.execute(
            "INSERT INTO p0_root_terminals(thread_id, turn_id, call_id, reason, recorded_at) VALUES('th_prev','turn_1','c1','GX_ACCEPTED',?)",
            (rec_8s,),
        )
        conn.commit()

        roots = object.__new__(Roots)
        roots.conn = conn
        roots.run_id = "gxr_1b"
        roots.mode = mock.Mock(decision_task=mock.Mock(return_value=True))
        roots.terminal_products = mock.Mock(due={}, fresh={})
        roots.active_turns = {"th_prev": "turn_1"}
        task = {"task_id": "t_next", "input_json": json.dumps({"brief": {"scope": "run", "goal_version": 1}})}

        with mock.patch("gx_core.p0.harness_policy.active", return_value=True):
            # At 8s with exact turn still active -> settles (fixes 5.0s cutoff 24-41ms race)
            self.assertEqual(roots._predecessor_thread_settling(task, {"pool_id": "oauth"}), "th_prev")
            # Different turn active -> never waits
            roots.active_turns = {"th_prev": "turn_other"}
            self.assertIsNone(roots._predecessor_thread_settling(task, {"pool_id": "oauth"}))
            # Inactive turn -> never waits on HELD alone
            roots.active_turns = {}
            self.assertIsNone(roots._predecessor_thread_settling(task, {"pool_id": "oauth"}))
            # Past 15s cap even if active -> never waits indefinitely
            roots.active_turns = {"th_prev": "turn_1"}
            conn.execute("UPDATE p0_root_terminals SET recorded_at=? WHERE thread_id='th_prev'", (rec_16s,))
            self.assertIsNone(roots._predecessor_thread_settling(task, {"pool_id": "oauth"}))

    def test_drain_ready_frames_is_fair_bounded_and_skips_in_transaction(self):
        conn = self._setup_db()
        roots = object.__new__(Roots)
        roots.conn = conn
        roots.terminal_products = mock.Mock()
        order = []
        c1 = mock.Mock(is_closed=False, callbacks_paused=False)
        c2 = mock.Mock(is_closed=False, callbacks_paused=False)
        c1.drain_events.side_effect = lambda: (order.append("p1"), len(order) < 4)[1]
        c2.drain_events.side_effect = lambda: (order.append("p2"), len(order) < 4)[1]
        roots.clients = {"p1": c1, "p2": c2}
        roots.client = None

        self.assertTrue(roots._drain_ready_frames(max_rounds=4))
        self.assertEqual(order[:4], ["p1", "p2", "p1", "p2"])
        roots.terminal_products.flush.assert_called_once()

        # Never drains inside an open write transaction
        conn.execute("BEGIN IMMEDIATE")
        try:
            self.assertFalse(roots._drain_ready_frames())
        finally:
            conn.rollback()


if __name__ == "__main__":
    unittest.main()
