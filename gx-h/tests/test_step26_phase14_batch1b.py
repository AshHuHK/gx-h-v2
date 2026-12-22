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
        from gx_core.hostobs.app_server_client import AppServerClient, AppServerDisconnected, Transport

        class _MemTransport(Transport):
            def __init__(self, lines):
                self._lines = list(lines)
                self.closed = False
                self.read_fds = ()

            @property
            def has_buffered_stdout(self):
                return bool(self._lines)

            def write_line(self, line: bytes, timeout: float) -> None:
                pass

            def read_line(self, timeout: float) -> bytes:
                if not self._lines:
                    raise AppServerDisconnected("eof")
                item = self._lines.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

            def close(self) -> None:
                self.closed = True

        conn = self._setup_db()
        roots = object.__new__(Roots)
        roots.conn = conn
        roots.terminal_products = mock.Mock()
        roots.default_pool = "p1"
        roots.client = None
        roots._pool_failures = {}
        roots._pool_retry_at = {}
        roots._pool_losses = {}
        roots.loaded = set()
        roots.active_turns = {"th_prev": "turn_1"}
        roots._child_turns = {}
        roots._meter_only = set()
        roots.delivery = None
        roots.heartbeats = mock.Mock(check_after={})

        seen = []
        frame = (json.dumps({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"threadId": "th_prev", "turn": {"id": "turn_1", "status": "completed"}},
        }) + "\n").encode("utf-8")

        def _on_notif(rec):
            seen.append(rec.message["method"])
            if rec.message["method"] == "turn/completed":
                roots.active_turns.pop(rec.message["params"]["threadId"], None)

        # Real AppServerClient with buffered turn/completed frame on p1 + disconnecting p2
        t1 = _MemTransport([frame])
        c1 = AppServerClient(None, transport=t1, on_notification=_on_notif)
        c1.start()
        t2 = _MemTransport([AppServerDisconnected("boom")])
        c2 = AppServerClient(None, transport=t2, on_notification=_on_notif)
        c2.start()
        roots.clients = {"p1": c1, "p2": c2}

        # Real pump_ready_once dispatches callback, updates predecessor state before claim, and isolates p2 disconnect!
        self.assertTrue(roots._drain_ready_frames(max_rounds=4))
        self.assertEqual(seen, ["turn/completed"])
        self.assertNotIn("th_prev", roots.active_turns)
        self.assertIn("p2", roots._pool_losses)
        roots.terminal_products.flush.assert_called_once()

        # Respects callbacks_paused
        t3 = _MemTransport([frame])
        c3 = AppServerClient(None, transport=t3, on_notification=_on_notif)
        c3.start()
        c3._callbacks_paused = True
        roots.clients = {"p1": c3}
        self.assertFalse(roots._drain_ready_frames(max_rounds=2))
        self.assertTrue(c3.has_buffered_input)

        # Fair round-robin ordering across two pools and bounded by max_rounds
        order = []
        m1 = mock.Mock(is_closed=False, callbacks_paused=False)
        m2 = mock.Mock(is_closed=False, callbacks_paused=False)
        m1.pump_ready_once.side_effect = lambda: (order.append("p1"), len(order) < 4)[1]
        m2.pump_ready_once.side_effect = lambda: (order.append("p2"), len(order) < 4)[1]
        roots.clients = {"p1": m1, "p2": m2}
        self.assertTrue(roots._drain_ready_frames(max_rounds=4))
        self.assertEqual(order[:4], ["p1", "p2", "p1", "p2"])

        # Never pumps inside an open write transaction
        conn.execute("BEGIN IMMEDIATE")
        try:
            self.assertFalse(roots._drain_ready_frames())
        finally:
            conn.rollback()


if __name__ == "__main__":
    unittest.main()
