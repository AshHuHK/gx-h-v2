"""Step 4 Architecture Convergence Tests (Q1.1 + Q2 + Q4 + Gate/Guidance Contracts).

Covers all converged items from Codex G-249/G-250/G-252 and Claude G-251/G-253:
  1. Q1.1: Registration-time stdlib inspect.signature binding in `_GoalMethods.register`
           and `_GoalTools.register` (rejects mismatched shapes immediately without executing;
           passes all 150 installed plugins).
  2. Q2:   Node-scoped `fault_triage.brief_incidents(node_ids=...)` projection into module briefs:
           - Uses real `fault_triage.record_node_failure` coalescing across two seats on the same
             capability in BOTH insertion orders (`A then B` and `B then A`) + 12 newer unrelated
             active incidents -> target module always gets its own incident, NEVER receives the
             other seat's `gxa_aaaaa` or cross-seat coalesced `diagnosis`/`recommended_action`,
             and healthy modules get `[]`.
  3. Q4:   Cold-resume `T1 -> T2` delivery, materialization, wait cleanup, and audit convergence:
           - Isolated copy of real `midrun_revise` DB (`gxr_01m9sk1cj4zkp6bbm9`):
             * Directly drives `_materialize` across (a) transient `-32000` error (raises, no fallback),
               (b) `acknowledged` non-terminal `turn/start` + `_missing_thread` (raises OutcomeUnknown),
               (c) `state='sending'` + `_missing_thread` (raises OutcomeUnknown), and
               (d) confirmed `_missing_thread` + `terminal_status='interrupted'` (enters fallback,
                   closes ONLY the explicitly superseded `lead_turn:...` wait while preserving an
                   unrelated open `resume:other_turn` wait on the same root).
             * Directly drives `_ended_turn` with a late `T1` completion after fallback -> ignored.
             * Verifies idempotent `fallback_new_thread` recording alongside `resumed_same_thread`.
           - Synthetic Lead/Module/Guidance fixtures:
             * Guidance cold fallback updates `p0_module_guidance` row projection
               (`continuation_mode`, `resumed_thread_id`, `fallback_reason`) visible via
               `history_for_module()` while preserving the original `resumed_event_id`.
  4. Gate: `consumption_gate.record_receipt_and_eligibility` raises `SchemaInvalid` when a
           verification receipt member omits `eligibility_status` (never silently fabricating
           `INELIGIBLE_UNASSESSED`).
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.errors import OutcomeUnknown, SchemaInvalid
from gx_core.p0 import consumption_gate, fault_triage, module_guidance, module_hierarchy, roots, waits
from gx_core.hostobs.app_server_client import AppServerResponseError, ReceivedMessage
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


def _rpc_err(code: int, message: str) -> AppServerResponseError:
    return AppServerResponseError(
        ReceivedMessage(receive_seq=1, message={"id": 1, "error": {"code": code, "message": message}})
    )


class Step4ArchConvergenceTests(unittest.TestCase):
    def test_01_q1_goal_method_and_tool_signature_binding_rejects_bad_and_passes_all_150_plugins(self):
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

        # GoalTool registration applies the same ruler for handler(ctx, arguments)
        treg = author_api._GoalTools()
        with self.assertRaises(TypeError) as tctx:
            treg.register(
                name="gx_demo_bad_tool",
                capability="demo-cap@3",
                schema={"type": "object", "properties": {}},
                handler=lambda only_one_arg: {},
                description="bad tool",
            )
        self.assertIn("gx_demo_bad_tool", str(tctx.exception))

        tool_called = []
        treg.register(
            name="gx_demo_good_tool",
            capability="demo-cap@3",
            schema={"type": "object", "properties": {}},
            handler=lambda ctx, arguments: tool_called.append((ctx, arguments)),
            description="good tool",
        )
        self.assertEqual(tool_called, [], "GoalTool signature validation MUST NOT execute handler!")

        # All 150 installed plugins MUST still bootstrap with 0 failures!
        wp = json.loads((GXH_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        selected = [tuple(p["path"].split("/")) for p in wp.get("plugins", [])]
        loaded = loader.bootstrap(selected=selected)
        self.assertEqual(loaded.failures, {})
        self.assertEqual(len(loaded.plugins), len(selected))

    def test_02_q2_module_fault_incidents_no_cross_seat_leak_and_post_filter_limit(self):
        # Verify BOTH insertion orders (A then B, and B then A) through real record_node_failure,
        # plus 12 newer unrelated incidents that must NOT push node_b out of its scoped brief!
        for order in (("A_first", "B_first")):
            with self.subTest(order=order):
                conn = store.open_store(":memory:")
                conn.execute("PRAGMA foreign_keys=OFF")
                fault_triage.ensure_tables(conn)
                now = "2026-12-14T00:00:00Z"
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, objective, workflow_id, status, inputs_json, budget_json, created_at, updated_at) "
                    "VALUES('r1', 'proj_q2', 'q2 test', 'science_grid@2', 'ACTIVE', '{}', '{}', ?, ?)",
                    (now, now),
                )

                node_a = {"node_id": "node_a", "branch_id": "br_a", "job_id": None}
                node_b = {"node_id": "node_b", "branch_id": "br_b", "job_id": None}
                seq = (
                    [(node_a, "SCHEMA_INVALID: bad input gxa_aaaaa"), (node_b, "SCHEMA_INVALID: bad input gxa_bbbbb")]
                    if order == "A_first"
                    else [(node_b, "SCHEMA_INVALID: bad input gxa_bbbbb"), (node_a, "SCHEMA_INVALID: bad input gxa_aaaaa")]
                )
                for nd, rsn in seq:
                    fault_triage.record_node_failure(
                        conn, "r1", nd, capability="meter@1", reason=rsn,
                    )

                # Add 12 newer unrelated active incidents AFTER meter@1 so a premature SQL LIMIT 12 would drop meter@1!
                for idx in range(12):
                    fault_triage.record_node_failure(
                        conn,
                        "r1",
                        {"node_id": f"node_unrel_{idx}", "branch_id": f"br_unrel_{idx}", "job_id": None},
                        capability=f"other-tool-{idx}@1",
                        reason=f"EXECUTION_FAILED: unrelated failure {idx} gxa_secret_{idx}",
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

                # Module B sees its own meter@1 incident even after 12 newer unrelated incidents,
                # and NEVER sees Module A's node_a, gxa_aaaaa, or coalesced cross-seat diagnosis text!
                mb = fault_triage.brief_incidents(conn, "r1", node_ids=["node_b"])
                self.assertEqual(len(mb), 1)
                self.assertEqual(mb[0]["capability_id"], "meter@1")
                self.assertEqual(mb[0]["affected_node_ids"], ["node_b"])
                self.assertEqual(mb[0]["occurrence_count"], 1)
                self.assertNotIn("diagnosis", mb[0])
                self.assertNotIn("recommended_action", mb[0])
                serialized_b = json.dumps(mb)
                self.assertNotIn("gxa_aaaaa", serialized_b)
                self.assertNotIn("node_a", serialized_b)
                self.assertNotIn("gxa_secret_", serialized_b)

                # Healthy module with no failed nodes gets []
                self.assertEqual(fault_triage.brief_incidents(conn, "r1", node_ids=["node_healthy"]), [])

                # Unscoped Run Lead query retains full coalesced diagnosis + decision tracker (capped at 12 + 1)
                lead_all = fault_triage.brief_incidents(conn, "r1")
                self.assertEqual(len(lead_all), 13)
                self.assertIn("diagnosis", lead_all[0])
                conn.close()

    def test_03_q4_midrun_revise_materialize_guards_wait_cleanup_and_late_turn(self):
        if not MIDRUN_DB.is_file():
            self.skipTest("Real midrun_revise DB not present on this host")

        def _open_mem_copy() -> tuple[sqlite3.Connection, str]:
            src = sqlite3.connect(f"file:{MIDRUN_DB}?mode=ro&immutable=1", uri=True)
            mem = sqlite3.connect(":memory:")
            src.backup(mem)
            src.close()
            mem.row_factory = sqlite3.Row
            rid = mem.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
            return mem, rid

        # Part A: Existing fallback root in real midrun_revise resolves to fresh start:<root_key> and idempotent audit
        mem, run_id = _open_mem_copy()
        fb_row = dict(
            mem.execute(
                "SELECT * FROM p0_roots WHERE run_id=? AND task_id IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        )
        owner = _DummyRootOwner(mem, run_id)
        self.assertEqual(owner._active_same_thread_continuation(fb_row), (None, None))
        self.assertIsNone(owner._first_turn_delivery_id(fb_row))
        start_key = "start:" + fb_row["root_key"]
        self.assertIsNone(
            mem.execute("SELECT 1 FROM p0_root_deliveries WHERE run_id=? AND event_id=?", (run_id, start_key)).fetchone()
        )
        lc = owner._task_lead_continuation(fb_row)
        owner._record_continuation_binding(fb_row, fb_row["thread_id"], gc=None, mc=None, lc=lc, fallback_reason="rollout_unavailable")
        owner._record_continuation_binding(fb_row, fb_row["thread_id"], gc=None, mc=None, lc=lc, fallback_reason="rollout_unavailable")
        after = mem.execute(
            "SELECT json_extract(payload_json,'$.continuation_mode') AS mode, "
            "json_extract(payload_json,'$.thread_id') AS tid FROM events WHERE run_id=? AND kind=? ORDER BY event_id",
            (run_id, module_hierarchy.EVENT_LEAD_THREAD_RESUMED),
        ).fetchall()
        self.assertEqual(
            [(r["mode"], r["tid"]) for r in after],
            [("resumed_same_thread", lc["resume_thread_id"]), ("fallback_new_thread", fb_row["thread_id"])],
        )
        mem.close()

        # Part B: Drive _materialize directly across transient error, acknowledged non-terminal,
        # sending, and confirmed missing+interrupted + wait-cleanup control + late T1 _ended_turn!
        def _prepare_pre_fallback_state():
            conn, rid = _open_mem_copy()
            # Reset the task back to pre-fallback T1 binding (just before T1 lost its rollout)
            t1_row = dict(
                conn.execute(
                    "SELECT * FROM p0_roots WHERE run_id=? AND thread_id=? LIMIT 1",
                    (rid, lc["resume_thread_id"]),
                ).fetchone()
            )
            task_id = fb_row["task_id"]
            attempt = fb_row["attempt"]
            lease_id = fb_row["lease_id"]
            t_input = json.loads(conn.execute("SELECT input_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0])
            lc_pre = {
                **t_input["lead_continuation"],
                "fallback_used": False,
                "previous_root": {
                    "root_key": t1_row["root_key"],
                    "task_id": t1_row["task_id"],
                    "attempt": t1_row["attempt"],
                    "lease_id": t1_row["lease_id"],
                    "brief": t1_row["brief"],
                    "tool_names_json": t1_row["tool_names_json"],
                },
            }
            t_input["lead_continuation"] = lc_pre
            conn.execute("DELETE FROM p0_roots WHERE root_key=?", (fb_row["root_key"],))
            conn.execute("UPDATE tasks SET input_json=? WHERE task_id=?", (json.dumps(t_input), task_id))
            conn.execute(
                "UPDATE p0_roots SET task_id=?, attempt=?, lease_id=? WHERE root_key=?",
                (task_id, attempt, lease_id, t1_row["root_key"]),
            )
            conn.execute(
                "UPDATE leases SET principal=?, expires_at='2099-01-01T00:00:00Z' WHERE lease_id=?",
                (t1_row["thread_id"], lease_id),
            )
            conn.commit()
            return conn, rid, dict(conn.execute("SELECT * FROM p0_roots WHERE root_key=?", (t1_row["root_key"],)).fetchone())

        # (b1) Transient RPC error (-32000) MUST raise directly and NEVER call _fallback_lead_row!
        conn, rid, row_t1 = _prepare_pre_fallback_state()
        own = _DummyRootOwner(conn, rid)
        fb_calls = []
        with patch.object(own, "_resume", side_effect=_rpc_err(-32000, "temporary backend timeout")), \
             patch.object(own, "_fallback_lead_row", side_effect=lambda *a, **k: fb_calls.append(a)):
            with self.assertRaises(AppServerResponseError):
                own._materialize(row_t1)
        self.assertEqual(fb_calls, [], "Transient -32000 MUST NOT trigger fallback!")
        conn.close()

        # (b2) Acknowledged non-terminal turn (terminal_status=NULL) + _missing_thread MUST raise OutcomeUnknown!
        conn, rid, row_t1 = _prepare_pre_fallback_state()
        conn.execute(
            "UPDATE p0_root_turn_usage SET terminal_status=NULL WHERE thread_id=?",
            (row_t1["thread_id"],),
        )
        conn.commit()
        own = _DummyRootOwner(conn, rid)
        fb_calls = []
        with patch.object(own, "_resume", side_effect=_rpc_err(-32600, f"thread not found: {row_t1['thread_id']}")), \
             patch.object(own, "_fallback_lead_row", side_effect=lambda *a, **k: fb_calls.append(a)):
            with self.assertRaises(OutcomeUnknown):
                own._materialize(row_t1)
        self.assertEqual(fb_calls, [], "Acknowledged non-terminal turn MUST block fallback!")
        conn.close()

        # (b3) state='sending' delivery + _missing_thread MUST raise OutcomeUnknown!
        conn, rid, row_t1 = _prepare_pre_fallback_state()
        conn.execute(
            "UPDATE p0_root_deliveries SET state='sending' WHERE run_id=? AND thread_id=? AND event_id LIKE 'lead_turn:%'",
            (rid, row_t1["thread_id"]),
        )
        conn.commit()
        own = _DummyRootOwner(conn, rid)
        fb_calls = []
        with patch.object(own, "_resume", side_effect=_rpc_err(-32600, f"thread not found: {row_t1['thread_id']}")), \
             patch.object(own, "_fallback_lead_row", side_effect=lambda *a, **k: fb_calls.append(a)):
            with self.assertRaises(OutcomeUnknown):
                own._materialize(row_t1)
        self.assertEqual(fb_calls, [], "state='sending' delivery MUST block fallback!")
        conn.close()

        # (b4) Confirmed _missing_thread + interrupted turn enters fallback, closes ONLY superseded wait
        #      (preserving an unrelated open `resume:unrelated` wait on the same root!), AND late T1
        #      completion passed into `_ended_turn` does NOT record a task failure on T2!
        conn, rid, row_t1 = _prepare_pre_fallback_state()
        superseded_key = f"lead_turn:{row_t1['task_id']}:a{row_t1['attempt']}"
        unrelated_key = "resume:unrelated_turn_wait"
        waits.begin(conn, row_t1["root_key"], "provider_backoff", superseded_key)
        waits.begin(conn, row_t1["root_key"], "provider_backoff", unrelated_key)
        conn.commit()
        own = _DummyRootOwner(conn, rid)
        t2_tid = "thr_fallback_t2_test"
        with patch.object(own, "_new_row") as mock_new_row:
            def _make_fresh(*, task=None, lease=None, attempt=None):
                rk2 = "rk_fallback_t2"
                conn.execute(
                    "INSERT INTO p0_roots(root_key, run_id, task_id, attempt, lease_id, role, thread_id, cwd, model, effort, provider, state, brief, tool_names_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rk2, rid, task["task_id"], attempt, lease, row_t1["role"], t2_tid,
                        row_t1["cwd"] + "_t2", row_t1["model"], row_t1["effort"], row_t1["provider"],
                        "bound", row_t1["brief"], row_t1["tool_names_json"],
                    ),
                )
                return dict(conn.execute("SELECT * FROM p0_roots WHERE root_key=?", (rk2,)).fetchone())
            mock_new_row.side_effect = _make_fresh

            def _resume_side(tid, *, meter_only=False):
                if tid == row_t1["thread_id"]:
                    raise _rpc_err(-32600, f"thread not found: {tid}")
                own.loaded.add(tid)

            with patch.object(own, "_resume", side_effect=_resume_side):
                got_tid = own._materialize(row_t1)

        self.assertEqual(got_tid, t2_tid)
        sup_wait = conn.execute(
            "SELECT ended_at FROM p0_attempt_waits WHERE root_key=? AND wait_key=?",
            (row_t1["root_key"], superseded_key),
        ).fetchone()
        unrel_wait = conn.execute(
            "SELECT ended_at FROM p0_attempt_waits WHERE root_key=? AND wait_key=?",
            (row_t1["root_key"], unrelated_key),
        ).fetchone()
        self.assertIsNotNone(sup_wait["ended_at"], "Superseded delivery wait MUST be closed on fallback!")
        self.assertIsNone(unrel_wait["ended_at"], "Unrelated open resume:* wait MUST NOT be closed by prefix!")

        # Late T1 turn/completed delivered to _ended_turn MUST NOT fail the task!
        old_deliv = conn.execute(
            "SELECT turn_id FROM p0_root_deliveries WHERE run_id=? AND thread_id=? AND event_id=?",
            (rid, row_t1["thread_id"], superseded_key),
        ).fetchone()
        before_fail = conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND kind LIKE '%failure%'", (rid,)
        ).fetchone()[0]
        own._ended_turn(row_t1["thread_id"], {"id": old_deliv["turn_id"], "status": "interrupted"})
        after_fail = conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND kind LIKE '%failure%'", (rid,)
        ).fetchone()[0]
        self.assertEqual(after_fail, before_fail, "Late T1 turn completion MUST NOT fail fallback task!")
        conn.close()

    def test_04_q4_guidance_projection_sync_and_consumption_gate_missing_status_rejected(self):
        conn = store.open_store(":memory:")
        conn.execute("PRAGMA foreign_keys=OFF")
        for sql_file in ("roots.sql", "root_delivery.sql", "waits.sql"):
            p = GXH_ROOT / "gx_core/p0" / sql_file
            if p.is_file():
                conn.executescript(p.read_text(encoding="utf-8"))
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

        # 2. Guidance continuation: preserves first resumed_event_id AND syncs row projection for history_for_module()!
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

        # First resumed_event_id preserved; row projection & history_for_module() reflect fallback TG2!
        grow = conn.execute("SELECT * FROM p0_module_guidance WHERE guidance_id='g1'").fetchone()
        self.assertEqual(grow["resumed_event_id"], first_eid)
        self.assertEqual(grow["continuation_mode"], "fallback_successor_thread")
        self.assertEqual(grow["resumed_thread_id"], "TG2")
        self.assertEqual(grow["fallback_reason"], "missing")
        hist = module_guidance.history_for_module(conn, "r1", "m1")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["continuation_mode"], "fallback_successor_thread")
        self.assertEqual(hist[0]["resumed_thread_id"], "TG2")
        self.assertEqual(hist[0]["fallback_reason"], "missing")
        g_evs = conn.execute(
            "SELECT json_extract(payload_json,'$.continuation_mode') AS m, json_extract(payload_json,'$.resumed_thread_id') AS t "
            "FROM events WHERE kind=? ORDER BY event_id",
            (module_guidance.EVENT_RESUMED,),
        ).fetchall()
        self.assertEqual([(r["m"], r["t"]) for r in g_evs], [("resumed_same_thread", "TG1"), ("fallback_successor_thread", "TG2")])

        # 3. Claude G-253 / G-255 Must-Fix:
        #    (a) Receipt admission boundary (OutputVerifier.assess, outside _settle txn) catches
        #        missing eligibility_status and emits a fail-closed UNASSESSED receipt with
        #        evaluation_error & empty consumption_eligibility so _settle + budget still commit!
        from gx_core.jobs.verification import OutputVerifier, RECEIPT_SCHEMA
        cand_sha = "b" * 64
        ov = OutputVerifier(
            operator_version="test-verifier/1",
            verifier_id="test.verifier@1",
            evaluate=lambda **_kw: {
                "schema": RECEIPT_SCHEMA,
                "job_id": "gxj_bad_receipt",
                "run_id": "r1",
                "capability": "demo-cap@1",
                "operator_version": "test-verifier/1",
                "overall_scientific_verdict": "VERIFIED",
                "published_outputs": [{"output_name": "cand.cif", "sha256": cand_sha}],
                "schema_validation": {"valid": True, "checked_count": 1},
                "consumption_eligibility": [
                    {
                        "member_id": "cand_missing_status",
                        "structure_sha256": cand_sha,
                        "output_name": "cand.cif",
                        "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                    }
                ],
            },
        )
        rcpt = ov.assess(
            conn=conn,
            run_id="r1",
            job_id="gxj_bad_receipt",
            capability="demo-cap@1",
            admission={},
            manifest_doc={},
            raw_outputs={},
            documents_out={},
            staged_files={"cand.cif": (Path("cand.cif"), cand_sha)},
            staged_docs={},
            bound_outputs={},
        )
        self.assertEqual(rcpt.document["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rcpt.document["consumption_eligibility"], [])
        self.assertIn("cand_missing_status", rcpt.document["evaluation_error"]["message"])
        # Fail-closed receipt records cleanly into SQLite with 0 fabricated member rows
        consumption_gate.record_receipt_and_eligibility(
            conn,
            run_id="r1",
            job_id="gxj_bad_receipt",
            capability="demo-cap@1",
            receipt_artifact_ref="gxa_rcpt_admitted",
            receipt_sha256="a" * 64,
            receipt_doc=rcpt.document,
            published_by_name={"cand.cif": {"artifact_ref": "gxa_cand", "sha256": cand_sha}},
            settlement_event_id=1,
        )
        admitted_row = conn.execute(
            "SELECT overall_scientific_verdict, summary_json FROM p0_sci_verification_receipts WHERE job_id='gxj_bad_receipt'"
        ).fetchone()
        self.assertEqual(admitted_row["overall_scientific_verdict"], "UNASSESSED")
        self.assertTrue(json.loads(admitted_row["summary_json"])["evaluation_error"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM p0_consumption_eligibility_log WHERE job_id='gxj_bad_receipt'").fetchone()[0],
            0,
        )

        #    (b) Direct call to record_receipt_and_eligibility with missing eligibility_status
        #        raises SchemaInvalid BEFORE writing any receipt/log rows (100% atomic)!
        with self.assertRaises(SchemaInvalid) as gctx:
            consumption_gate.record_receipt_and_eligibility(
                conn,
                run_id="r1",
                job_id="gxj_bad_direct",
                capability="demo-cap@1",
                receipt_artifact_ref="gxa_rcpt_direct",
                receipt_sha256="c" * 64,
                receipt_doc={
                    "overall_scientific_verdict": "VERIFIED",
                    "schema_valid": True,
                    "consumption_eligibility": [
                        {
                            "member_id": "cand_missing_status",
                            "structure_sha256": cand_sha,
                            "output_name": "cand.cif",
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                        }
                    ],
                },
                published_by_name={"cand.cif": {"artifact_ref": "gxa_cand", "sha256": cand_sha}},
                settlement_event_id=2,
            )
        self.assertIn("cand_missing_status", str(gctx.exception))
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM p0_sci_verification_receipts WHERE job_id='gxj_bad_direct'").fetchone()[0],
            0,
            "Atomic pre-validation MUST write 0 partial rows on SchemaInvalid!",
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
