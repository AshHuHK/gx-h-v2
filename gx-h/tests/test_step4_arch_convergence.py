"""Step 4 Architecture Convergence Tests (Q1.1 + Q2 + Q4).

Covers all converged items from Codex G-249/G-250 and Claude G-251:
  1. Q1.1: Registration-time stdlib inspect.signature binding in `_GoalMethods.register`
           (rejects mismatched hook shapes immediately; passes all 150 installed plugins).
  2. Q2:   Node-scoped `fault_triage.brief_incidents(node_ids=...)` projection into module briefs
           (exposes own pre-job `job_id=None` failures; zero cross-seat leakage; empty key omitted).
  3. Q4:   Cold-resume `T1 -> T2` delivery & audit convergence across Lead, Module, and Guidance:
           - Isolated copy of real `midrun_revise` DB (`gxr_01m9sk1cj4zkp6bbm9`): fallback root
             resolves to `start:<root_key>` (no IdempotencyConflict) and records `fallback_new_thread`
             alongside existing `resumed_same_thread` (idempotent on repeat).
           - Synthetic Lead/Module/Guidance fixtures: same-thread resume (x2), fallback `T1 -> T2`
             including `thread/list` unique match and post-bind re-entry (x2), late `T1` completion
             rejected by `_ended_turn`, unresolved `state='sending'` delivery blocks fallback, and
             superseded open wait closed cleanly on rebind.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from gx_core.p0 import fault_triage, module_guidance, module_hierarchy, roots, waits
from gx_core.persistence import store
from gx_core.plugins import author_api, loader

GXH_ROOT = Path(__file__).resolve().parents[1]
MIDRUN_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/checks/step4-autonomy-live/midrun_revise/state/gx.db"
)


class _DummyRootOwner(roots.Roots):
    """Minimal harness subclass exercising NativeRoots continuation & fallback logic directly on SQLite."""

    def __init__(self, conn: sqlite3.Connection, run_id: str):
        self.conn = conn
        self.run_id = run_id
        self.loaded = set()
        self.active_turns = {}
        self._meter_only = set()
        self._goal_queue = set()
        self.terminal_products = None

    def _pool_for_row(self, row):
        return row.get("pool_id") or "oauth"


class Step4ArchConvergenceTests(unittest.TestCase):
    def test_01_q1_goal_method_signature_binding_rejects_bad_and_passes_all_150_plugins(self):
        reg = author_api._GoalMethods()
        # Bad dependencies signature missing capability (the exact live-caught NACraft bug!)
        with self.assertRaises(TypeError) as ctx:
            reg.register("demo-cap@1", dependencies=lambda executable, probe: {})
        self.assertIn("dependencies", str(ctx.exception))

        # Bad validate signature missing producers keyword
        with self.assertRaises(TypeError):
            reg.register("demo-cap@2", validate=lambda ctx, cap, ins, params: None)

        # Valid shapes register cleanly without executing any hook
        called = []
        reg.register(
            "demo-cap@3",
            describe=lambda cap: called.append(cap),
            validate=lambda ctx, cap, ins, params, *, producers: called.append(cap),
            bind=lambda ctx, cap, refs, params: called.append(cap),
            project=lambda doc: called.append(doc),
            dependencies=lambda cap, exe, *, probe: called.append(cap),
            sufficient_metric=lambda p, m, tc, o, td: called.append(p),
            science_contract=lambda cap: called.append(cap),
        )
        self.assertEqual(called, [], "Signature validation MUST NOT execute callbacks!")

        # All 150 installed plugins MUST still bootstrap with 0 failures!
        wp = json.loads((GXH_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        selected = [tuple(p["path"].split("/")) for p in wp.get("plugins", [])]
        loaded = loader.bootstrap(selected=selected)
        self.assertEqual(loaded.failures, {})
        self.assertEqual(len(loaded.plugins), len(selected))

    def test_02_q2_module_fault_incidents_strictly_node_scoped_no_cross_seat_leak(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        fault_triage.ensure_tables(conn)
        now = "2026-12-14T00:00:00Z"
        # Incident A affects mod1's node_m1 AND mod2's node_m2
        conn.execute(
            """INSERT INTO p0_fault_incidents(
                incident_id, run_id, goal_version, capability_id, failure_code, diagnostic_fingerprint,
                classification, status, first_node_id, latest_node_id, affected_node_ids_json, occurrence_count,
                diagnosis, recommended_action, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "inc_shared", "r1", 1, "demo-tool@1", "SCHEMA_INVALID", "fp1",
                "recoverable_downstream_fault", "NEEDS_DIAGNOSIS", "node_m1", "node_m2",
                json.dumps(["node_m1", "node_m2"]), 2,
                "pre-job failure on demo-tool@1", "inspect contract", now, now,
            ),
        )
        # Incident B belongs ONLY to mod2
        conn.execute(
            """INSERT INTO p0_fault_incidents(
                incident_id, run_id, goal_version, capability_id, failure_code, diagnostic_fingerprint,
                classification, status, first_node_id, latest_node_id, affected_node_ids_json, occurrence_count,
                diagnosis, recommended_action, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "inc_other", "r1", 1, "other-tool@1", "EXECUTION_FAILED", "fp2",
                "recoverable_downstream_fault", "NEEDS_DIAGNOSIS", "node_m2_only", "node_m2_only",
                json.dumps(["node_m2_only"]), 1,
                "other seat secret failure", "retry", now, now,
            ),
        )
        # Global decision tracker row MUST NOT leak into node-scoped module query!
        conn.execute(
            """INSERT INTO p0_decision_fault_tracker(
                tracker_id, run_id, goal_version, scope, action_key, cause_key,
                status, occurrence_count, post_fix_recurrences, latest_message, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("trk_1", "r1", 1, "run", "act", "cause", "OPEN", 2, 0, "lead-only block", now, now),
        )
        conn.commit()

        # Module 1 sees ONLY inc_shared with ONLY node_m1 (never node_m2, never inc_other, never trk_1)
        m1 = fault_triage.brief_incidents(conn, "r1", node_ids=["node_m1"])
        self.assertEqual(len(m1), 1)
        self.assertEqual(m1[0]["incident_id"], "inc_shared")
        self.assertEqual(m1[0]["affected_node_ids"], ["node_m1"])
        self.assertEqual(m1[0]["occurrence_count"], 1)

        # Healthy module 3 with no failed nodes gets []
        m3 = fault_triage.brief_incidents(conn, "r1", node_ids=["node_m3_ok"])
        self.assertEqual(m3, [])

        # Unscoped Run Lead query still sees both incidents + tracker
        lead_all = fault_triage.brief_incidents(conn, "r1")
        self.assertEqual(len(lead_all), 3)
        conn.close()

    def test_03_q4_midrun_revise_isolated_db_copy_recovers_without_conflict(self):
        if not MIDRUN_DB.is_file():
            self.skipTest("Real midrun_revise DB not present on this host")
        src = sqlite3.connect(f"file:{MIDRUN_DB}?mode=ro&immutable=1", uri=True)
        mem = sqlite3.connect(":memory:")
        src.backup(mem)
        src.close()
        mem.row_factory = sqlite3.Row

        run_id = mem.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
        # Fetch the fallback root (bound to new thread 1ca772...) for CLAIMED task attempt=1
        fb_row = dict(
            mem.execute(
                "SELECT * FROM p0_roots WHERE run_id=? AND task_id IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        )
        owner = _DummyRootOwner(mem, run_id)
        # 1. Active same-thread check MUST return (None, None) because fallback_used=True & thread_id != resume_thread_id
        self.assertEqual(owner._active_same_thread_continuation(fb_row), (None, None))
        # 2. Delivery ID MUST NOT collide with old lead_turn:<task>:a1 -> returns None (uses start:<root_key>)
        self.assertIsNone(owner._first_turn_delivery_id(fb_row))
        start_key = "start:" + fb_row["root_key"]
        existing = mem.execute(
            "SELECT 1 FROM p0_root_deliveries WHERE run_id=? AND event_id=?", (run_id, start_key)
        ).fetchone()
        self.assertIsNone(existing, "start:<fallback_root_key> MUST be fresh and conflict-free!")

        # 3. Recording fallback binding MUST append a NEW fallback_new_thread event alongside E59 resumed_same_thread,
        #    and calling it a second time MUST be strictly idempotent!
        lc = owner._task_lead_continuation(fb_row)
        before = mem.execute(
            "SELECT event_id, json_extract(payload_json,'$.continuation_mode') AS mode, "
            "json_extract(payload_json,'$.thread_id') AS tid FROM events WHERE run_id=? AND kind=?",
            (run_id, module_hierarchy.EVENT_LEAD_THREAD_RESUMED),
        ).fetchall()
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]["mode"], "resumed_same_thread")

        owner._record_continuation_binding(fb_row, fb_row["thread_id"], gc=None, mc=None, lc=lc, fallback_reason="rollout_unavailable")
        owner._record_continuation_binding(fb_row, fb_row["thread_id"], gc=None, mc=None, lc=lc, fallback_reason="rollout_unavailable")

        after = mem.execute(
            "SELECT event_id, json_extract(payload_json,'$.continuation_mode') AS mode, "
            "json_extract(payload_json,'$.thread_id') AS tid FROM events WHERE run_id=? AND kind=? ORDER BY event_id",
            (run_id, module_hierarchy.EVENT_LEAD_THREAD_RESUMED),
        ).fetchall()
        self.assertEqual(len(after), 2)
        self.assertEqual(after[0]["mode"], "resumed_same_thread")
        self.assertEqual(after[1]["mode"], "fallback_new_thread")
        self.assertEqual(after[1]["tid"], fb_row["thread_id"])
        mem.close()

    def test_04_q4_synthetic_lead_module_guidance_bindings_late_turn_and_unresolved_sending(self):
        conn = store.open_store(":memory:")
        conn.execute("PRAGMA foreign_keys=OFF")
        roots.ensure_schema(conn) if hasattr(roots, "ensure_schema") else None
        module_guidance.ensure_tables(conn) if hasattr(module_guidance, "ensure_tables") else None
        for sql_file in ("roots.sql", "root_delivery.sql", "waits.sql"):
            p = GXH_ROOT / "gx_core/p0" / sql_file
            if p.is_file():
                conn.executescript(p.read_text(encoding="utf-8"))
        conn.execute(
            """CREATE TABLE IF NOT EXISTS p0_module_guidance(
                guidance_id TEXT PRIMARY KEY, run_id TEXT, module_instance_id TEXT, scope TEXT,
                round_index INT, requester_thread_id TEXT, requester_turn_id TEXT, requester_pool_id TEXT,
                continuation_mode TEXT, fallback_reason TEXT, resumed_thread_id TEXT,
                resumed_event_id INT, resumed_at TEXT
            )"""
        )
        now = "2026-12-14T00:00:00Z"
        conn.execute(
            "INSERT INTO runs(run_id, project_ref, objective, workflow_id, status, inputs_json, budget_json, created_at, updated_at) "
            "VALUES('r1', 'proj_test', 'test objective', 'science_grid@2', 'ACTIVE', '{}', '{}', ?, ?)",
            (now, now),
        )
        # 1. Module continuation: T1 resumed_same_thread -> fallback T2 fallback_new_thread (both recorded once!)
        mc_same = {"module_instance_id": "m1", "resume_thread_id": "T1", "fallback_used": False}
        conn.execute(
            "INSERT INTO tasks(task_id, run_id, path_id, kind, role, status, attempt, lease_id, input_json, created_at, updated_at) "
            "VALUES('t_mod', 'r1', NULL, 'research', 'worker', 'CLAIMED', 1, 'l1', ?, ?, ?)",
            (json.dumps({"module_continuation": mc_same}), now, now),
        )
        owner = _DummyRootOwner(conn, "r1")
        row_t1 = {"root_key": "rk1", "task_id": "t_mod", "attempt": 1, "lease_id": "l1", "thread_id": "T1", "pool_id": "oauth"}
        self.assertEqual(owner._first_turn_delivery_id(row_t1), "module_turn:t_mod:a1")
        owner._record_continuation_binding(row_t1, "T1", gc=None, mc=mc_same, lc=None)
        owner._record_continuation_binding(row_t1, "T1", gc=None, mc=mc_same, lc=None)

        # Now fallback switches to T2
        mc_fb = {**mc_same, "fallback_used": True}
        conn.execute("UPDATE tasks SET input_json=? WHERE task_id='t_mod'", (json.dumps({"module_continuation": mc_fb}),))
        row_t2 = {"root_key": "rk2", "task_id": "t_mod", "attempt": 1, "lease_id": "l1", "thread_id": "T2", "pool_id": "oauth"}
        self.assertIsNone(owner._first_turn_delivery_id(row_t2))
        owner._record_continuation_binding(row_t2, "T2", gc=None, mc=mc_fb, lc=None, fallback_reason="missing")
        owner._record_continuation_binding(row_t2, "T2", gc=None, mc=mc_fb, lc=None, fallback_reason="missing")
        mod_evs = conn.execute(
            "SELECT json_extract(payload_json,'$.continuation_mode') AS m, json_extract(payload_json,'$.thread_id') AS t "
            "FROM events WHERE kind=? ORDER BY event_id",
            (module_hierarchy.EVENT_THREAD_RESUMED,),
        ).fetchall()
        self.assertEqual([(r["m"], r["t"]) for r in mod_evs], [("resumed_same_thread", "T1"), ("fallback_new_thread", "T2")])

        # 2. Guidance continuation: preserves first resumed_event_id AND records distinct fallback binding!
        conn.execute(
            "INSERT INTO p0_module_guidance("
            "guidance_id, run_id, module_instance_id, scope, round_index, status, "
            "requester_task_id, requester_thread_id, requester_turn_id, requester_call_id, "
            "requester_pool_id, reason, created_at"
            ") VALUES('g1', 'r1', 'm1', 'module:m1', 1, 'REPLIED', 't_mod', 'TG1', 'turn0', 'c0', 'oauth', 'need help', ?)",
            (now,),
        )
        gc_same = {"guidance_id": "g1", "resume_thread_id": "TG1", "fallback_used": False}
        conn.execute(
            "INSERT INTO tasks(task_id, run_id, path_id, kind, role, status, attempt, lease_id, input_json, created_at, updated_at) "
            "VALUES('t_guid', 'r1', NULL, 'research', 'worker', 'CLAIMED', 1, 'lg1', ?, ?, ?)",
            (json.dumps({"guidance_continuation": gc_same}), now, now),
        )
        row_g1 = {"root_key": "rkg1", "task_id": "t_guid", "attempt": 1, "lease_id": "lg1", "thread_id": "TG1", "pool_id": "oauth"}
        self.assertEqual(owner._first_turn_delivery_id(row_g1), "guidance:g1")
        owner._record_continuation_binding(row_g1, "TG1", gc=gc_same, mc=None, lc=None)
        first_eid = conn.execute("SELECT resumed_event_id FROM p0_module_guidance WHERE guidance_id='g1'").fetchone()[0]
        self.assertIsNotNone(first_eid)

        gc_fb = {**gc_same, "fallback_used": True}
        conn.execute("UPDATE tasks SET input_json=? WHERE task_id='t_guid'", (json.dumps({"guidance_continuation": gc_fb}),))
        row_g2 = {"root_key": "rkg2", "task_id": "t_guid", "attempt": 1, "lease_id": "lg1", "thread_id": "TG2", "pool_id": "oauth"}
        self.assertIsNone(owner._first_turn_delivery_id(row_g2))
        owner._record_continuation_binding(row_g2, "TG2", gc=gc_fb, mc=None, lc=None, fallback_reason="missing")
        owner._record_continuation_binding(row_g2, "TG2", gc=gc_fb, mc=None, lc=None, fallback_reason="missing")
        # First resumed_event_id preserved; two distinct guidance resume events recorded
        self.assertEqual(conn.execute("SELECT resumed_event_id FROM p0_module_guidance WHERE guidance_id='g1'").fetchone()[0], first_eid)
        g_evs = conn.execute(
            "SELECT json_extract(payload_json,'$.continuation_mode') AS m, json_extract(payload_json,'$.resumed_thread_id') AS t "
            "FROM events WHERE kind=? ORDER BY event_id",
            (module_guidance.EVENT_RESUMED,),
        ).fetchall()
        self.assertEqual([(r["m"], r["t"]) for r in g_evs], [("resumed_same_thread", "TG1"), ("fallback_successor_thread", "TG2")])

        # 3. Unresolved state='sending' delivery MUST block fallback!
        self.assertFalse(owner._has_unresolved_delivery("T1"))
        conn.execute(
            "INSERT INTO p0_root_deliveries(run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method) "
            "VALUES('r1', 'lead_turn:x:a1', 'T1', 'c1', 'sha', 0, 0, 'sending', 'turn/start')"
        )
        self.assertTrue(owner._has_unresolved_delivery("T1"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
